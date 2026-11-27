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
    return {"status": "ok", "message": "ClipFast Server Running!"}

@app.post("/clip")
def create_clip(req: ClipRequest, bg: BackgroundTasks):
    if req.end <= req.start:
        raise HTTPException(400, "End time must be greater than start time.")

    dur = min(req.end - req.start, 180.0)
    uid = uuid.uuid4().hex
    raw_tpl = f"/tmp/{uid}_raw.%(ext)s"
    out_file = f"/tmp/{uid}_clip.mp4"
    max_h = "1080" if req.quality == "1080p" else "720"
    fmt = f"bv*[height<={max_h}][ext=mp4]+ba[ext=m4a]/b[height<={max_h}][ext=mp4]/b[ext=mp4]/best"

    cmd = ["yt-dlp", "--no-playlist", "--no-cache-dir", "-f", fmt, "--merge-output-format", "mp4",
           "--download-sections", f"*{req.start}-{req.start + dur}", "--force-keyframes-at-cuts",
           "-o", raw_tpl, req.url.strip()]
    p = subprocess.run(cmd, capture_output=True, text=True)
    used_sec = (p.returncode == 0)

    if not used_sec:
        cmd2 = ["yt-dlp", "--no-playlist", "--no-cache-dir", "-f", fmt, "--merge-output-format", "mp4",
                "-o", raw_tpl, req.url.strip()]
        p2 = subprocess.run(cmd2, capture_output=True, text=True)
        if p2.returncode != 0:
            raise HTTPException(500, f"Download failed: {p2.stderr[-250:]}")

    raw_file = next((os.path.join("/tmp", f) for f in os.listdir("/tmp") if f.startswith(f"{uid}_raw.")), None)
    if not raw_file:
        raise HTTPException(500, "Video file not found.")

    pan = max(0.0, min(1.0, 0.5 + (req.pan / 100.0)))
    if req.ratio == "9:16":
        w, h = (1080, 1920) if req.quality == "1080p" else (720, 1280)
        vf = f"crop='if(gt(a,9/16),trunc(ih*9/16/2)*2,iw)':'if(gt(a,9/16),ih,trunc(iw*16/9/2)*2)':'max(0,min(iw-ow,(iw-ow)*{pan}))':'(ih-oh)/2',scale={w}:{h}"
    elif req.ratio == "1:1":
        s = 1080 if req.quality == "1080p" else 720
        vf = f"crop='min(iw,ih)':'min(iw,ih)':'max(0,min(iw-ow,(iw-ow)*{pan}))':'(ih-oh)/2',scale={s}:{s}"
    else:
        w, h = (1920, 1080) if req.quality == "1080p" else (1280, 720)
        vf = f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2"

    ff = ["ffmpeg", "-y"] + ([] if used_sec else ["-ss", str(req.start), "-t", str(dur)]) + [
        "-i", raw_file, "-vf", vf, "-c:v", "libx264", "-preset", "veryfast",
        "-crf", "23", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart", out_file
    ]
    fp = subprocess.run(ff, capture_output=True, text=True)
    if fp.returncode != 0 or not os.path.exists(out_file):
        cleanup([raw_file, out_file])
        raise HTTPException(500, f"FFmpeg error: {fp.stderr[-250:]}")

    bg.add_task(cleanup, [raw_file, out_file])
    return FileResponse(out_file, media_type="video/mp4", filename=f"clipfast_{req.ratio.replace(':', 'x')}.mp4")
