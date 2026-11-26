"""TubeGrab - step 2: health check + a bare page that downloads one video
as a browser-friendly MP4 (H.264/AAC, faststart).

The download runs synchronously in this step (the page waits until it's done).
Background jobs and the JSON API come in step 3.
"""

import html
import logging
import re
import shutil

import yt_dlp
from fastapi import FastAPI, Form, HTTPException
from fastapi.responses import FileResponse, HTMLResponse

from app import media
from app.media import DOWNLOAD_DIR, MAX_HEIGHT, TMP_DIR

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
  <button type="submit">Download</button><br>
  <label><input type="checkbox" name="force_reencode" value="1"> Force re-encode (testing the fallback)</label>
</form>
<p><small>Step 2: the page waits until the download finishes.</small></p>
{body}
</body></html>"""


@app.on_event("startup")
def startup() -> None:
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    shutil.rmtree(TMP_DIR, ignore_errors=True)  # leftovers from an interrupted download
    log.info("TubeGrab started. yt-dlp %s, downloads in %s, max height %sp",
             yt_dlp.version.__version__, DOWNLOAD_DIR, MAX_HEIGHT)


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "yt_dlp_version": yt_dlp.version.__version__}


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return PAGE.format(body="")


def error_page(msg: str) -> str:
    return PAGE.format(body=f"<p><b>Error:</b> {html.escape(msg)}</p>")


@app.post("/download", response_class=HTMLResponse)
def do_download(url: str = Form(...), force_reencode: str = Form("")) -> str:
    # Plain `def` so FastAPI runs it in a worker thread and /health stays responsive.
    url = url.strip()
    log.info("Download requested: %s (force_reencode=%s)", url, bool(force_reencode))
    try:
        r = media.download(url, force_reencode=bool(force_reencode))
    except yt_dlp.utils.DownloadError as e:
        log.error("yt-dlp failed for %s: %s", url, e)
        return error_page(str(e))
    except Exception as e:  # noqa: BLE001
        log.exception("Failed for %s", url)
        return error_page(str(e))

    c = r.check
    ok = "OK" if (c.browser_ok and c.faststart) else "PROBLEM"
    body = (
        f"<p>Done: <b>{html.escape(r.title)}</b></p>"
        "<ul>"
        f"<li>Size: {r.size / 1_000_000:.1f} MB, {c.width}x{c.height}</li>"
        f"<li>Video: {c.video_codec}, audio: {c.audio_codec}, faststart: {'yes' if c.faststart else 'no'}"
        f" &rarr; <b>{ok}</b></li>"
        f"<li>{'Re-encoded with ffmpeg (fallback)' if r.reencoded else 'Native YouTube H.264/AAC, remuxed only (no re-encode)'}</li>"
        "</ul>"
        f'<p><a href="/files/{r.path.name}">Save MP4</a> &nbsp; '
        f'<a href="/files/{r.path.name}?inline=1" target="_blank">Play in browser</a></p>'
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
