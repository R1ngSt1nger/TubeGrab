"""TubeGrab HTTP app: JSON job API (see API.md) + a minimal web page."""

from __future__ import annotations

import logging
import re
import secrets
import unicodedata
import shutil
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote

import yt_dlp
from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel

from app import config
from app.jobs import JobStore
from app.urls import UrlError, parse_video_id

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("tubegrab")

VERSION = "1.1"
STATIC = Path(__file__).parent / "static"
store = JobStore(config.MAX_CONCURRENT)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    config.DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    shutil.rmtree(config.TMP_DIR, ignore_errors=True)  # leftovers from an interrupted download
    log.info(
        "TubeGrab " + VERSION + " started. yt-dlp %s | downloads in %s | max %sp, %s min, %s MB | "
        "%s at once | keep %sh | API key %s",
        yt_dlp.version.__version__, config.DOWNLOAD_DIR, config.MAX_HEIGHT,
        config.MAX_DURATION_MINUTES, config.MAX_FILESIZE_MB, config.MAX_CONCURRENT,
        config.RETENTION_HOURS, "required" if config.API_KEY else "off",
    )
    stop = threading.Event()

    def cleanup_loop() -> None:
        while True:
            try:
                store.cleanup()
            except Exception:  # noqa: BLE001 - never let the cleaner die
                log.exception("Cleanup failed")
            if stop.wait(config.CLEANUP_INTERVAL_SECONDS):
                return

    threading.Thread(target=cleanup_loop, name="cleanup", daemon=True).start()
    yield
    stop.set()


app = FastAPI(title="TubeGrab", version=VERSION, lifespan=lifespan,
              description="YouTube to MP4 (H.264/AAC) downloader. See API.md.")


# --- errors: always {"error_code": ..., "error": ...} ----------------------------

class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        self.status, self.code, self.message = status, code, message


@app.exception_handler(ApiError)
async def api_error_handler(_req: Request, exc: ApiError) -> JSONResponse:
    return JSONResponse({"error_code": exc.code, "error": exc.message}, status_code=exc.status)


@app.exception_handler(RequestValidationError)
async def validation_handler(_req: Request, _exc: RequestValidationError) -> JSONResponse:
    return JSONResponse(
        {"error_code": "bad_request", "error": 'Send JSON like {"url": "https://youtu.be/..."}.'},
        status_code=400,
    )


@app.exception_handler(Exception)
async def unexpected_handler(_req: Request, exc: Exception) -> JSONResponse:
    log.exception("Unhandled error: %s", exc)
    return JSONResponse({"error_code": "internal", "error": "Something went wrong in TubeGrab. Check its logs."},
                        status_code=500)


# --- optional API key ---------------------------------------------------------

def require_key(request: Request) -> None:
    if not config.API_KEY:
        return
    # Header for TopGreen/curl; cookie so the web page's plain download links work.
    given = request.headers.get("x-api-key") or request.cookies.get("tubegrab_key") or ""
    if not secrets.compare_digest(given.encode(), config.API_KEY.encode()):
        raise ApiError(401, "unauthorized", "Missing or wrong API key.")


api = APIRouter(prefix="/api", dependencies=[Depends(require_key)])


class JobIn(BaseModel):
    url: str
    # v1.1 clips. Typed loosely so bad values give invalid_clip, not bad_request.
    start_seconds: Any = None
    end_seconds: Any = None


def parse_clip(start: Any, end: Any) -> tuple[float | None, float | None]:
    """Validate clip times; rounded to 0.1 s. Raises ApiError(400, invalid_clip)."""
    def num(value: Any, name: str) -> float | None:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value \
                or value in (float("inf"), float("-inf")):
            raise ApiError(400, "invalid_clip", f"{name} must be a number of seconds.")
        if value < 0:
            raise ApiError(400, "invalid_clip", f"{name} can't be negative.")
        return round(float(value), 1)

    s = num(start, "The start time")
    e = num(end, "The end time")
    if e is not None and e <= (s or 0):
        raise ApiError(400, "invalid_clip", "The end time must be after the start time.")
    # Keep whole seconds as ints in the JSON (75, not 75.0)
    tidy = lambda x: int(x) if x is not None and x == int(x) else x  # noqa: E731
    return tidy(s), tidy(e)


def clip_label(start: float | None, end: float | None) -> str:
    """(75, 110) -> '1m15s-1m50s'"""
    def t(x: float) -> str:
        x = round(x, 1)
        h, rem = divmod(x, 3600)
        m, sec = divmod(rem, 60)
        out = (f"{int(h)}h" if h else "") + (f"{int(m)}m" if m or h else "")
        return out + (f"{sec:g}s" if sec or not out else "")
    return f"{t(start or 0)}-{t(end) if end is not None else 'end'}"


def get_job_or_404(job_id: str):
    job = store.get(job_id)
    if not job:
        raise ApiError(404, "not_found", "No such job (it may have expired).")
    return job


def safe_filename(title: str | None, fallback: str) -> str:
    name = re.sub(r'[\x00-\x1f\x7f<>:"/\\|?*]+', " ", title or "").strip(" .")
    name = re.sub(r"\s+", " ", name)[:150].strip()
    return f"{name or fallback}.mp4"


def content_disposition(filename: str, kind: str) -> str:
    """Both forms: plain filename= (ASCII, for curl -J and simple clients) and
    filename*= (UTF-8, used by browsers for accents/emoji)."""
    ascii_name = unicodedata.normalize("NFKD", filename).encode("ascii", "ignore").decode()
    ascii_name = re.sub(r"\s+", " ", ascii_name).strip().replace(" .mp4", ".mp4")
    if not re.search(r"[A-Za-z0-9]", ascii_name.removesuffix(".mp4")):  # title was all non-ASCII
        ascii_name = "video.mp4"
    return f"{kind}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}"


@api.get("/info")
def info() -> dict:
    return {
        "max_height": config.MAX_HEIGHT,
        "max_duration_seconds": config.MAX_DURATION_MINUTES * 60,
        "max_filesize_bytes": config.MAX_FILESIZE_MB * 1024 * 1024,
        "retention_hours": config.RETENTION_HOURS,
        "max_concurrent": config.MAX_CONCURRENT,
        "auth_required": bool(config.API_KEY),
        "yt_dlp_version": yt_dlp.version.__version__,
        "version": VERSION,
        "clips": True,
    }


@api.post("/jobs")
def create_job(body: JobIn) -> JSONResponse:
    try:
        video_id = parse_video_id(body.url)
    except UrlError as e:
        raise ApiError(400, e.code, e.message) from None
    start, end = parse_clip(body.start_seconds, body.end_seconds)
    job, created = store.submit(video_id, start, end)
    if not created:
        log.info("Job %s re-used for %s", job.id, video_id)
    return JSONResponse(job.to_dict(), status_code=202 if created else 200)


@api.get("/jobs")
def list_jobs() -> dict:
    return {"jobs": [j.to_dict() for j in store.list()]}


@api.get("/jobs/{job_id}")
def get_job(job_id: str) -> dict:
    return get_job_or_404(job_id).to_dict()


@api.get("/jobs/{job_id}/file")
def get_file(job_id: str, inline: int = 0) -> FileResponse:
    job = get_job_or_404(job_id)
    if job.status != "done":
        raise ApiError(409, "not_ready", "The video isn't finished downloading yet.")
    if not job.path or not job.path.is_file():
        raise ApiError(404, "not_found", "The file has expired or been deleted.")
    title = job.title
    if not job.clip.whole:
        title = f"{title or job.video_id} ({clip_label(job.start_seconds, job.end_seconds)})"
    disposition = content_disposition(safe_filename(title, job.video_id),
                                      "inline" if inline else "attachment")
    return FileResponse(job.path, media_type="video/mp4",
                        headers={"Content-Disposition": disposition})


@api.delete("/jobs/{job_id}", status_code=204)
def delete_job(job_id: str) -> Response:
    if not store.delete(job_id):
        raise ApiError(404, "not_found", "No such job (it may have expired).")
    return Response(status_code=204)


app.include_router(api)


# --- health + web page ----------------------------------------------------------

@app.get("/health")
def health() -> dict:
    return {"status": "ok", "version": VERSION, "yt_dlp_version": yt_dlp.version.__version__}


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(STATIC / "index.html", media_type="text/html")
