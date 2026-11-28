import os
import time
import uuid
import threading
import subprocess
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel

app = FastAPI(title="ClipFast Studio Async v3.0")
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

@app.get("/")
def health():
    return {
        "status": "ok",
        "version": "3.0-async",
        "async": True,
        "cookies_loaded": bool(os.environ.get("YOUTUBE_COOKIES", "").strip()),
        "message": "ClipFast Async v3.0 Ready!",
    }

def run_clip_worker(job_id: str, req: ClipRequest):
    job = JOBS[job_id]
    raw_file = None
    out_file = f"/tmp/{job_id}_clip.mp4"
    job["out_file"] = out_file
    try:
        dur = max(1.0, min(float(req.end) - float(req.start), 90.0))
        url = req.url.strip()
        cookie_file = get_cookie_file()

        q = req.quality if req.quality in ("540p", "720p", "1080p") else "540p"
        max_h = "1080" if q == "1080p" else ("720" if q == "720p" else "540")
        fmt = f"b[height<={max_h}][ext=mp4]/bv*[height<={max_h}][ext=mp4]+ba[ext=m4a]/b[height<={max_h}]/best"
        raw_tpl = f"/tmp/{job_id}_raw.%(ext)s"

        job.update(status="downloading", progress=15, stage="Connecting to video stream...")
        is_yt = any(k in url.lower() for k in ("youtube.com", "youtu.be"))
        strategies = (
            [
                ["--extractor-args", "youtube:player_client=mweb"],
                ["--extractor-args", "youtube:player_client=web"],
                [],
            ]
            if cookie_file
            else [
                ["--extractor-args", "youtube:player_client=android_vr"],
                ["--extractor-args", "youtube:player_client=tv_embedded"],
                ["--extractor-args", "youtube:player_client=ios"],
            ]
        ) if is_yt else [[]]

        downloaded = False
        last_err = "Could not download video segment."
        for idx, extra in enumerate(strategies):
            job.update(
                status="downloading",
                progress=18 + idx * 9,
                stage=f"Downloading clip segment ({idx + 1}/{len(strategies)})...",
            )
            cmd = [
                "yt-dlp", "--no-playlist", "--no-cache-dir",
                "--geo-bypass", "--socket-timeout", "15",
                "-f", fmt, "--merge-output-format", "mp4",
                "--download-sections", f"*{req.start}-{req.start + dur}",
                "-o", raw_tpl,
            ] + extra
            if cookie_file:
                cmd += ["--cookies", cookie_file]
            cmd.append(url)
            try:
                p = subprocess.run(cmd, capture_output=True, text=True, timeout=50)
                if p.returncode == 0:
                    downloaded = True
                    break
                last_err = (p.stderr or p.stdout or last_err)[-300:]
            except subprocess.TimeoutExpired:
                last_err = "Download timed out — try a shorter clip (10-15s) or 540p."

        if not downloaded:
            job.update(status="error", progress=0, stage="Download failed", error=last_err)
            return

        raw_file = next(
            (os.path.join("/tmp", f) for f in os.listdir("/tmp") if f.startswith(f"{job_id}_raw.")),
            None,
        )
        job["raw_file"] = raw_file
        if not raw_file or not os.path.exists(raw_file):
            job.update(status="error", progress=0, stage="Error", error="Downloaded video file missing.")
            return

        job.update(status="processing", progress=62, stage=f"Cropping {req.ratio} & encoding {q} MP4...")
        pan = max(0.0, min(1.0, 0.5 + (float(req.pan) / 100.0)))
        if req.ratio == "9:16":
            w, h = (1080, 1920) if q == "1080p" else ((720, 1280) if q == "720p" else (540, 960))
            vf = (
                "crop='if(gt(a,9/16),trunc(ih*9/16/2)*2,iw)':"
                "'if(gt(a,9/16),ih,trunc(iw*16/9/2)*2)':"
                f"'max(0,min(iw-ow,(iw-ow)*{pan}))':'(ih-oh)/2',scale={w}:{h}"
            )
        elif req.ratio == "1:1":
            s = 1080 if q == "1080p" else (720 if q == "720p" else 540)
            vf = f"crop='min(iw,ih)':'min(iw,ih)':'max(0,min(iw-ow,(iw-ow)*{pan}))':'(ih-oh)/2',scale={s}:{s}"
        else:
            w, h = (1920, 1080) if q == "1080p" else ((1280, 720) if q == "720p" else (960, 540))
            vf = f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2"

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

