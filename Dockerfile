# Deno is the JavaScript runtime yt-dlp uses to solve YouTube's JS challenges.
FROM denoland/deno:bin AS deno

FROM python:3.13-slim-trixie

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# ffmpeg (includes ffprobe) is needed by yt-dlp for merging video and MP3 extraction
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

COPY --from=deno /deno /usr/local/bin/deno

# Fixed UID/GID so a bind-mounted ./downloads folder can be owned by the same user
ARG APP_UID=1000
ARG APP_GID=1000
RUN groupadd -g "${APP_GID}" appuser \
    && useradd -u "${APP_UID}" -g appuser -d /app -M -s /usr/sbin/nologin appuser

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

# Application code stays owned by root, so the app cannot modify itself
COPY app.py .
COPY templates/ templates/
COPY static/ static/

RUN mkdir -p /app/downloads /app/.cache \
    && chown appuser:appuser /app/downloads /app/.cache

USER appuser

ENV HOME=/app \
    XDG_CACHE_HOME=/app/.cache \
    DOWNLOAD_FOLDER=/app/downloads

EXPOSE 5000

HEALTHCHECK --interval=30s --timeout=10s --start-period=10s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5000/healthz', timeout=5)"]

# Exactly ONE worker: job state is kept in memory. Threads handle concurrency.
CMD ["gunicorn", "--workers", "1", "--threads", "8", \
     "--bind", "0.0.0.0:5000", "--worker-tmp-dir", "/dev/shm", \
     "--timeout", "120", "--graceful-timeout", "30", \
     "--access-logfile", "-", "app:app"]
