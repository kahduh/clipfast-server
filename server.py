import os
import re
import json
import time
import uuid
import threading
import subprocess
import urllib.request
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel

app = FastAPI(title="ClipFast Studio Async v3.1")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition"],
)

JOBS = {}

class ClipRequest(BaseModel):
    url: str
    start: float = 0.0
    end: float = 10.0
    ratio: str = "9:16"
    pan: float = 0.0
    quality: str = "540p"

def get_ytdlp_version():
    try:
        out = subprocess.run(["yt-dlp", "--version"], capture_output=True, text=True, timeout=5)
        return out.stdout.strip() or "unknown"
    except Exception:
        return "unknown"

def cleanup_old_jobs():
    now = time.time()
    for jid in list(JOBS.keys()):
        job = JOBS.get(jid)
        if job and (now - job.get("created_at", now) > 900):
            for k in ("raw_file", "out_file"):
                p = job.get(k)
                if p and os.path.exists(p):
                    try:
                        os.remove(p)
                    except Exception:
                        pass
            JOBS.pop(jid, None)

def get_cookie_file():
    cookies_txt = os.environ.get("YOUTUBE_COOKIES", "").strip()
    if cookies_txt:
        path = "/tmp/yt_cookies.txt"
        with open(path, "w", encoding="utf-8") as f:
            f.write(cookies_txt)
        return path
    return None

def extract_yt_id(url: str):
    patterns = [
        r"(?:v=|\/shorts\/|\/embed\/|\/live\/|youtu\.be\/)([A-Za-z0-9_-]{11})",
    ]
    for pat in patterns:
        m = re.search(pat, url)
        if m:
            return m.group(1)
    return None

def http_get_json(url: str, timeout: int = 10):
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="ignore"))

def fetch_unblocked_streams(video_id: str, max_h: int):
    # 1. Try Piped public API instances (bypass Render IP 403)
    piped_hosts = [
        "https://pipedapi.kavin.rocks",
        "https://pipedapi.adminforge.de",
        "https://api.piped.private.coffee",
        "https://pipedapi.r4fo.com",
    ]
    for host in piped_hosts:
        try:
            data = http_get_json(f"{host}/streams/{video_id}", timeout=10)
            vstreams = data.get("videoStreams") or []
            astreams = data.get("audioStreams") or []

            # Prefer combined (muxed) video+audio stream
            muxed = [
                s for s in vstreams
                if not s.get("videoOnly") and s.get("url") and (s.get("height") or 0) <= max_h
            ]
            if muxed:
                muxed.sort(key=lambda s: s.get("height") or 0, reverse=True)
                return muxed[0]["url"], None

            # Otherwise separate video + audio streams
            vonly = [
                s for s in vstreams
                if s.get("url") and (s.get("height") or 0) <= max_h
            ]
            if vonly and astreams:
                vonly.sort(key=lambda s: s.get("height") or 0, reverse=True)
                astreams.sort(key=lambda s: s.get("bitrate") or 0, reverse=True)
                if astreams[0].get("url"):
                    return vonly[0]["url"], astreams[0]["url"]
        except Exception:
            continue

    # 2. Try Invidious public API instances
    inv_hosts = [
        "https://inv.nadeko.net",
        "https://invidious.nerdvpn.de",
        "https://yewtu.be",
    ]
    for host in inv_hosts:
        try:
            data = http_get_json(f"{host}/api/v1/videos/{video_id}", timeout=10)
            fmts = data.get("formatStreams") or []
            valid = [f for f in fmts if f.get("url")]
            if valid:
                return valid[-1]["url"], None
        except Exception:
            continue

    return None, None

def build_vf(ratio: str, quality: str, pan_val: float):
    pan = max(0.0, min(1.0, 0.5 + (float(pan_val) / 100.0)))
    if ratio == "9:16":
        w, h = (1080, 1920) if quality == "1080p" else ((720, 1280) if quality == "720p" else (540, 960))
        return (
            "crop='if(gt(a,9/16),trunc(ih*9/16/2)*2,iw)':"
            "'if(gt(a,9/16),ih,trunc(iw*16/9/2)*2)':"
            f"'max(0,min(iw-ow,(iw-ow)*{pan}))':'(ih-oh)/2',scale={w}:{h}"
        )
    if ratio == "1:1":
        s = 1080 if quality == "1080p" else (720 if quality == "720p" else 540)
        return f"crop='min(iw,ih)':'min(iw,ih)':'max(0,min(iw-ow,(iw-ow)*{pan}))':'(ih-oh)/2',scale={s}:{s}"
    w, h = (1920, 1080) if quality == "1080p" else ((1280, 720) if quality == "720p" else (960, 540))
    return f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2"

@app.get("/")
def health():
    return {
        "status": "ok",
        "version": "3.0-async",
        "async": True,
        "yt_dlp_version": get_ytdlp_version(),
        "cookies_loaded": bool(os.environ.get("YOUTUBE_COOKIES", "").strip()),
        "message": "ClipFast Async v3.1 (Nightly + Fallback) Ready!",
    }

def run_clip_worker(job_id: str, req: ClipRequest):
    job = JOBS[job_id]
    raw_file = None
    out_file = f"/tmp/{job_id}_clip.mp4"
    job["out_file"] = out_file
    try:
        start_s = max(0.0, float(req.start))
        dur = max(1.0, min(float(req.end) - start_s, 90.0))
        url = req.url.strip()
        cookie_file = get_cookie_file()

        q = req.quality if req.quality in ("540p", "720p", "1080p") else "540p"
        max_h_int = 1080 if q == "1080p" else (720 if q == "720p" else 540)
        fmt = f"b[height<={max_h_int}][ext=mp4]/bv*[height<={max_h_int}]+ba/b[height<={max_h_int}]/best"
        raw_tpl = f"/tmp/{job_id}_raw.%(ext)s"
        vf = build_vf(req.ratio, q, req.pan)

        yt_id = extract_yt_id(url)
        is_yt = bool(yt_id)

        job.update(status="downloading", progress=12, stage="Connecting to video stream...")

        strategies = (
            [
                ["--extractor-args", "youtube:player_client=mweb", "--js-runtimes", "node", "--remote-components", "ejs:github"],
                ["--extractor-args", "youtube:player_client=web", "--js-runtimes", "node", "--remote-components", "ejs:github"],
                ["--js-runtimes", "node", "--remote-components", "ejs:github"],
            ]
            if (is_yt and cookie_file)
            else (
                [
                    ["--extractor-args", "youtube:player_client=tv", "--js-runtimes", "node", "--remote-components", "ejs:github"],
                    ["--extractor-args", "youtube:player_client=android_vr", "--js-runtimes", "node", "--remote-components", "ejs:github"],
                    ["--extractor-args", "youtube:player_client=web_embedded", "--js-runtimes", "node", "--remote-components", "ejs:github"],
                ]
                if is_yt
                else [[]]
            )
        )

        downloaded = False
        last_err = "Could not download video segment."
        for idx, extra in enumerate(strategies):
            job.update(
                status="downloading",
                progress=15 + idx * 10,
                stage=f"Fetching stream via engine ({idx + 1}/{len(strategies)})...",
            )
            cmd = [
                "yt-dlp", "--no-playlist", "--no-cache-dir",
                "--geo-bypass", "--socket-timeout", "15",
                "-f", fmt, "--merge-output-format", "mp4",
                "--download-sections", f"*{start_s}-{start_s + dur}",
                "-o", raw_tpl,
            ] + extra
            if cookie_file:
                cmd += ["--cookies", cookie_file]
            cmd.append(url)
            try:
                p = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
                if p.returncode == 0:
                    downloaded = True
                    break
                last_err = (p.stderr or p.stdout or last_err)[-300:]
            except subprocess.TimeoutExpired:
                last_err = "Download timed out — try 10-15s clip or 540p."

        # Fallback: Direct stream via Piped / Invidious if YouTube blocked Render IP
        if not downloaded and is_yt:
            job.update(status="downloading", progress=48, stage="YouTube blocked cloud IP — trying unblocked mirror...")
            v_url, a_url = fetch_unblocked_streams(yt_id, max_h_int)
            if v_url:
                job.update(status="processing", progress=62, stage=f"Cropping {req.ratio} & encoding {q} MP4...")
                if a_url:
                    ff = [
                        "ffmpeg", "-y",
                        "-ss", str(start_s), "-i", v_url,
                        "-ss", str(start_s), "-i", a_url,
                        "-t", str(dur),
                        "-map", "0:v:0", "-map", "1:a:0",
                        "-vf", vf,
                        "-c:v", "libx264", "-preset", "ultrafast", "-threads", "1",
                        "-crf", "25", "-pix_fmt", "yuv420p",
                        "-c:a", "aac", "-b:a", "96k",
                        "-movflags", "+faststart", out_file,
                    ]
                else:
                    ff = [
                        "ffmpeg", "-y",
                        "-ss", str(start_s), "-i", v_url,
                        "-t", str(dur),
                        "-vf", vf,
                        "-c:v", "libx264", "-preset", "ultrafast", "-threads", "1",
                        "-crf", "25", "-pix_fmt", "yuv420p",
                        "-c:a", "aac", "-b:a", "96k",
                        "-movflags", "+faststart", out_file,
                    ]
                fp = subprocess.run(ff, capture_output=True, text=True, timeout=95)
                if fp.returncode == 0 and os.path.exists(out_file) and os.path.getsize(out_file) > 1000:
                    size_bytes = os.path.getsize(out_file)
                    fname = f"clipfast_{req.ratio.replace(':', 'x')}_{q}.mp4"
                    job.update(
                        status="done",
                        progress=100,
                        stage="Clip Ready for Gallery!",
                        error=None,
                        filename=fname,
                        size_bytes=size_bytes,
                        download_url=f"/download/{job_id}",
                    )
                    return

        if not downloaded:
            hint = (
                "Render cloud IP is blocked by YouTube. Add fresh YOUTUBE_COOKIES in Render Environment, or use ClipsCutter / Upload Tab."
                if not cookie_file
                else "YouTube rejected cookies or blocked Render IP. Refresh YOUTUBE_COOKIES in Render Environment."
            )
            job.update(status="error", progress=0, stage="Download failed", error=f"{hint} | Detail: {last_err}")
            return

        raw_file = next(
            (os.path.join("/tmp", f) for f in os.listdir("/tmp") if f.startswith(f"{job_id}_raw.")),
            None,
        )
        job["raw_file"] = raw_file
        if not raw_file or not os.path.exists(raw_file):
            job.update(status="error", progress=0, stage="Error", error="Downloaded video file missing.")
            return

        job.update(status="processing", progress=68, stage=f"Cropping {req.ratio} & encoding {q} MP4...")
        ff = [
            "ffmpeg", "-y", "-i", raw_file, "-t", str(dur),
            "-vf", vf,
            "-c:v", "libx264", "-preset", "ultrafast", "-threads", "1",
            "-crf", "25", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "96k",
            "-movflags", "+faststart", out_file,
        ]
        fp = subprocess.run(ff, capture_output=True, text=True, timeout=95)
        if raw_file and os.path.exists(raw_file):
            try:
                os.remove(raw_file)
            except Exception:
                pass

        if fp.returncode != 0 or not os.path.exists(out_file):
            job.update(status="error", progress=0, stage="FFmpeg error", error=(fp.stderr or "Encode failed")[-260:])
            return

        size_bytes = os.path.getsize(out_file)
        fname = f"clipfast_{req.ratio.replace(':', 'x')}_{q}.mp4"
        job.update(
            status="done",
            progress=100,
            stage="Clip Ready for Gallery!",
            error=None,
            filename=fname,
            size_bytes=size_bytes,
            download_url=f"/download/{job_id}",
        )
    except Exception as exc:
        job.update(status="error", progress=0, stage="Error", error=str(exc)[-260:])

@app.post("/jobs")
def create_job(req: ClipRequest):
    if req.end <= req.start:
        raise HTTPException(status_code=400, detail="End time must be greater than start time.")
    cleanup_old_jobs()
    job_id = uuid.uuid4().hex[:12]
    JOBS[job_id] = {
        "job_id": job_id,
        "status": "queued",
        "progress": 5,
        "stage": "Job queued on server...",
        "error": None,
        "filename": "",
        "size_bytes": 0,
        "download_url": f"/download/{job_id}",
        "created_at": time.time(),
    }
    threading.Thread(target=run_clip_worker, args=(job_id, req), daemon=True).start()
    return {
        "job_id": job_id,
        "status": "queued",
        "progress": 5,
        "stage": "Job queued on server...",
    }

@app.get("/jobs/{job_id}")
def get_job(job_id: str):
    job = JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found or expired.")
    return {
        "job_id": job["job_id"],
        "status": job["status"],
        "progress": job["progress"],
        "stage": job["stage"],
        "error": job["error"],
        "filename": job["filename"],
        "size_bytes": job["size_bytes"],
        "download_url": job["download_url"],
    }

@app.get("/download/{job_id}")
def download_job(job_id: str):
    job = JOBS.get(job_id)
    if not job or job.get("status") != "done":
        raise HTTPException(status_code=404, detail="Clip not ready or expired.")
    out_file = job.get("out_file")
    if not out_file or not os.path.exists(out_file):
        raise HTTPException(status_code=404, detail="Clip file missing.")
    return FileResponse(out_file, media_type="video/mp4", filename=job["filename"])
