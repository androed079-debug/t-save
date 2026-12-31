FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir "yt-dlp[default,curl-cffi]" deno flask gunicorn requests
WORKDIR /app
COPY app.py .
CMD gunicorn -w 1 --threads 8 -t 0 -b 0.0.0.0:${PORT:-10000} app:app

EXPOSE 10000
