import os, uuid, subprocess
from fastapi import FastAPI, HTTPException, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel

app = FastAPI()
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition"],
)

class ClipRequest(BaseModel):
    url: str
    start: float = 0.0
    end: float = 15.0
    ratio: str = "9:16"
    pan: float = 0.0
    quality: str = "720p"

def cleanup(paths):
    for p in paths:
        try:
            if p and os.path.exists(p):
                os.remove(p)
        except Exception:
            pass

@app.get("/")
def health():
    return {"status": "ok", "message": "ClipFast Server Fast Mode!"}

def get_cookie_file():
    cookies_txt = os.environ.get("YOUTUBE_COOKIES", "").strip()
    if cookies_txt:
        path = "/tmp/yt_cookies.txt"
        with open(path, "w", encoding="utf-8") as f:
            f.write(cookies_txt)
        return path
    return None

@app.post("/clip")
def create_clip(req: ClipRequest, bg: BackgroundTasks):
    if req.end <= req.start:
        raise HTTPException(400, "End time must be greater than start time.")

    dur = min(req.end - req.start, 60.0)
    uid = uuid.uuid4().hex
    raw_tpl = f"/tmp/{uid}_raw.%(ext)s"
    out_file = f"/tmp/{uid}_clip.mp4"
    url = req.url.strip()
    cookie_file = get_cookie_file()

    # Low-RAM single-stream MP4 format for Render Free (512MB)
    fmt = "b[height<=720][ext=mp4]/bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720]/best"

    is_yt = any(k in url.lower() for k in ("youtube.com", "youtu.be"))
    strategies = [
        ["--extractor-args", "youtube:player_client=android_vr"],
        ["--extractor-args", "youtube:player_client=tv_embedded"],
        ["--extractor-args", "youtube:player_client=ios"],
    ] if is_yt else [[]]

    downloaded = False
    last_err = ""

    for extra_args in strategies:
        cmd = [
            "yt-dlp", "--no-playlist", "--no-cache-dir",
            "--geo-bypass", "--socket-timeout", "15",
            "-f", fmt, "--merge-output-format", "mp4",
            "--download-sections", f"*{req.start}-{req.start + dur}",
            "-o", raw_tpl,
        ] + extra_args
        if cookie_file:
            cmd += ["--cookies", cookie_file]
        cmd.append(url)

        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=35)
            if p.returncode == 0:
                downloaded = True
                break
            last_err = (p.stderr or p.stdout or "Failed")[-250:]
        except subprocess.TimeoutExpired:
            last_err = "Download timed out (server slow or blocked)."

    if not downloaded:
        raise HTTPException(500, f"Download failed: {last_err}")

    raw_file = next(
        (os.path.join("/tmp", f) for f in os.listdir("/tmp") if f.startswith(f"{uid}_raw.")),
        None,
    )
    if not raw_file:
        raise HTTPException(500, "Video file not found after download.")

    pan = max(0.0, min(1.0, 0.5 + (req.pan / 100.0)))
    if req.ratio == "9:16":
        vf = (
            f"crop='if(gt(a,9/16),trunc(ih*9/16/2)*2,iw)':"
            f"'if(gt(a,9/16),ih,trunc(iw*16/9/2)*2)':"
            f"'max(0,min(iw-ow,(iw-ow)*{pan}))':'(ih-oh)/2',scale=720:1280"
        )
    elif req.ratio == "1:1":
        vf = f"crop='min(iw,ih)':'min(iw,ih)':'max(0,min(iw-ow,(iw-ow)*{pan}))':'(ih-oh)/2',scale=720:720"
    else:
        vf = "scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2"

    # Ultrafast single-thread FFmpeg so Render 512MB RAM never hangs
    ff = [
        "ffmpeg", "-y", "-i", raw_file,
        "-t", str(dur),
        "-vf", vf,
        "-c:v", "libx264", "-preset", "ultrafast", "-threads", "1",
        "-crf", "26", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "96k",
        "-movflags", "+faststart", out_file,
    ]
    try:
        fp = subprocess.run(ff, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        cleanup([raw_file, out_file])
        raise HTTPException(500, "FFmpeg timeout: chhoti clip (10-15s) try karein.")

    if fp.returncode != 0 or not os.path.exists(out_file):
        cleanup([raw_file, out_file])
        raise HTTPException(500, f"FFmpeg error: {fp.stderr[-250:]}")

    bg.add_task(cleanup, [raw_file, out_file])
    return FileResponse(out_file, media_type="video/mp4", filename=f"clipfast_{req.ratio.replace(':', 'x')}.mp4")
