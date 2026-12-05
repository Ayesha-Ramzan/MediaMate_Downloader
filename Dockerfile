FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# JS runtime required by yt-dlp to solve YouTube challenges
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py .
COPY frontend/index.html frontend/index.html

ENV PORT=8000 HOST=0.0.0.0 BASE_DIR=/tmp/mediamate
EXPOSE 8000
CMD ["python", "app.py"]
