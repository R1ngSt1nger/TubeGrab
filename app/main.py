"""TubeGrab - step 1: health check + a bare page that downloads one video.

The download runs synchronously in this step (the page waits until it's done).
Background jobs and the JSON API come in step 3.
"""

import html
import logging
import os
import re
from pathlib import Path

import yt_dlp
from fastapi import FastAPI, Form, HTTPException
from fastapi.responses import FileResponse, HTMLResponse

DOWNLOAD_DIR = Path(os.environ.get("DOWNLOAD_DIR", "/data/downloads"))
MAX_HEIGHT = int(os.environ.get("MAX_HEIGHT", "1080"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("tubegrab")

app = FastAPI(title="TubeGrab")

# Finished files are named <youtube-video-id>.mp4
FILE_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{6,20}\.mp4$")

PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>TubeGrab</title></head>
<body>
<h1>TubeGrab</h1>
<form method="post" action="/download">
  <input name="url" size="60" placeholder="https://www.youtube.com/watch?v=..." required>
  <button type="submit">Download</button>
</form>
<p><small>Step 1: the page waits until the download finishes.</small></p>
{body}
</body></html>"""


@app.on_event("startup")
def startup() -> None:
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    log.info("TubeGrab started. yt-dlp %s, downloads in %s, max height %sp",
             yt_dlp.version.__version__, DOWNLOAD_DIR, MAX_HEIGHT)


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return PAGE.format(body="")


def download(url: str) -> dict:
    """Download one video as MP4 (H.264 + AAC where YouTube offers it)."""
    h = MAX_HEIGHT
    opts = {
        "outtmpl": str(DOWNLOAD_DIR / "%(id)s.%(ext)s"),
        # Prefer YouTube's native H.264 video + M4A audio so we only need to mux.
        # (Fallback re-encoding and faststart are added in step 2.)
        "format": (
            f"bv*[vcodec^=avc1][height<={h}]+ba[ext=m4a]"
            f"/b[ext=mp4][height<={h}]"
            f"/bv*[height<={h}]+ba/b"
        ),
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": False,
        "noprogress": True,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    return info


@app.post("/download", response_class=HTMLResponse)
def do_download(url: str = Form(...)) -> str:
    # Plain `def` so FastAPI runs it in a worker thread and /health stays responsive.
    url = url.strip()
    log.info("Download requested: %s", url)
    try:
        info = download(url)
    except yt_dlp.utils.DownloadError as e:
        log.error("yt-dlp failed for %s: %s", url, e)
        return PAGE.format(body=f"<p><b>Error:</b> {html.escape(str(e))}</p>")
    except Exception as e:  # noqa: BLE001
        log.exception("Unexpected error for %s", url)
        return PAGE.format(body=f"<p><b>Error:</b> {html.escape(str(e))}</p>")

    file_name = f"{info['id']}.mp4"
    path = DOWNLOAD_DIR / file_name
    if not path.exists():
        return PAGE.format(body="<p><b>Error:</b> download finished but no MP4 was produced.</p>")

    title = info.get("title") or info["id"]
    size_mb = path.stat().st_size / 1_000_000
    log.info("Done: %s (%s, %.1f MB, %sx%s, %s/%s)", title, file_name, size_mb,
             info.get("width"), info.get("height"), info.get("vcodec"), info.get("acodec"))
    body = (
        f"<p>Done: <b>{html.escape(title)}</b> ({size_mb:.1f} MB, {info.get('height')}p)</p>"
        f'<p><a href="/files/{file_name}">Save MP4</a> &nbsp; '
        f'<a href="/files/{file_name}?inline=1" target="_blank">Play in browser</a></p>'
    )
    return PAGE.format(body=body)


@app.get("/files/{file_name}")
def get_file(file_name: str, inline: int = 0) -> FileResponse:
    if not FILE_NAME_RE.match(file_name):
        raise HTTPException(status_code=404)
    path = DOWNLOAD_DIR / file_name
    if not path.is_file():
        raise HTTPException(status_code=404)
    disposition = "inline" if inline else "attachment"
    return FileResponse(path, media_type="video/mp4", filename=file_name,
                        content_disposition_type=disposition)
