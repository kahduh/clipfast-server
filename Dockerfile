FROM python:3.11-slim
RUN apt-get update && apt-get install -y ffmpeg nodejs ca-certificates && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir -U fastapi uvicorn python-multipart && \
    pip install --no-cache-dir -U --pre "yt-dlp[default]"
WORKDIR /app
COPY server.py .
CMD ["sh", "-c", "uvicorn server:app --host 0.0.0.0 --port ${PORT:-10000}"]

