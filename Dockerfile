# TubeGrab: YouTube -> MP4 downloader service
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=Australia/Melbourne \
    # Writable cache dirs for the non-root user (yt-dlp and Deno)
    HOME=/tmp \
    XDG_CACHE_HOME=/tmp/cache \
    DENO_DIR=/tmp/deno \
    DOWNLOAD_DIR=/data/downloads

# ffmpeg (muxing/faststart) and tzdata (Melbourne time in logs)
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg tzdata ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Deno: the JavaScript runtime yt-dlp uses to solve YouTube's JS challenges.
# `--pull` on rebuild fetches the latest Deno image.
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

WORKDIR /app

# App dependencies (change rarely)
COPY requirements.txt .
RUN pip install -r requirements.txt

# yt-dlp, kept in its own layer. The ADD below fetches yt-dlp's PyPI metadata,
# so when a new yt-dlp release comes out, the cache is busted and a plain
# `docker compose build` installs the newest version.
# "[default]" includes yt-dlp-ejs (YouTube challenge solver scripts).
ADD https://pypi.org/pypi/yt-dlp/json /tmp/yt-dlp-release.json
RUN pip install --upgrade "yt-dlp[default]" && rm /tmp/yt-dlp-release.json \
    && yt-dlp --version && deno --version | head -n1

COPY app ./app

# Non-root user (matches the host's UID/GID 1000 by default)
RUN useradd --uid 1000 --user-group --no-create-home --shell /usr/sbin/nologin tubegrab \
    && mkdir -p /data/downloads && chown -R tubegrab:tubegrab /data
USER tubegrab

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status == 200 else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
