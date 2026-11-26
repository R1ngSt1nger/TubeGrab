"""In-memory job store + background worker pool.

Jobs are lost on restart (by design: no database). At most MAX_CONCURRENT
downloads run at once; the rest wait as `queued`.
"""

from __future__ import annotations

import logging
import re
import secrets
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import yt_dlp

from app import config, media
from app.urls import canonical_url

log = logging.getLogger("tubegrab.jobs")

FINAL = ("done", "failed")


def now() -> datetime:
    return datetime.now().astimezone()  # local time (TZ=Australia/Melbourne)


class Cancelled(Exception):
    """Raised inside the download when the job was deleted mid-way."""


@dataclass
class Job:
    id: str
    url: str
    video_id: str
    status: str = "queued"
    progress: float | None = 0.0
    title: str | None = None
    duration: int | None = None
    width: int | None = None
    height: int | None = None
    filesize: int | None = None
    error_code: str | None = None
    error: str | None = None
    created_at: datetime = field(default_factory=now)
    finished_at: datetime | None = None
    path: Path | None = None
    cancelled: bool = False

    @property
    def expires_at(self) -> datetime | None:
        if self.status != "done" or not self.finished_at:
            return None
        return self.finished_at + timedelta(hours=config.RETENTION_HOURS)

    def to_dict(self) -> dict:
        iso = lambda d: d.isoformat(timespec="seconds") if d else None  # noqa: E731
        return {
            "id": self.id,
            "url": self.url,
            "video_id": self.video_id,
            "status": self.status,
            "progress": self.progress,
            "title": self.title,
            "duration_seconds": self.duration,
            "width": self.width,
            "height": self.height,
            "filesize_bytes": self.filesize,
            "file_url": f"/api/jobs/{self.id}/file" if self.status == "done" else None,
            "error_code": self.error_code,
            "error": self.error,
            "created_at": iso(self.created_at),
            "finished_at": iso(self.finished_at),
            "expires_at": iso(self.expires_at),
        }


def clean_ytdlp_error(e: Exception) -> str:
    """'ERROR: [youtube] abc: Video unavailable' -> 'Video unavailable'."""
    msg = str(e).strip()
    msg = re.sub(r"^ERROR:\s*", "", msg)
    msg = re.sub(r"^\[[^\]]+\]\s*[A-Za-z0-9_-]+:\s*", "", msg)
    return msg.splitlines()[0] if msg else "unknown error"


class JobStore:
    def __init__(self, max_concurrent: int):
        self._jobs: dict[str, Job] = {}  # insertion order = oldest first
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=max_concurrent, thread_name_prefix="download")

    # --- queries -----------------------------------------------------------

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def list(self) -> list[Job]:
        with self._lock:
            return list(reversed(self._jobs.values()))

    # --- commands ----------------------------------------------------------

    def submit(self, video_id: str) -> tuple[Job, bool]:
        """Return (job, created). Re-uses a live job for the same video."""
        with self._lock:
            for job in reversed(self._jobs.values()):
                if job.video_id != video_id or job.status == "failed":
                    continue
                if job.status != "done" or (job.path and job.path.is_file()):
                    return job, False
            job = Job(id=secrets.token_hex(5), url=canonical_url(video_id), video_id=video_id)
            self._jobs[job.id] = job
            self._trim()
        log.info("Job %s queued for %s", job.id, job.url)
        self._pool.submit(self._run, job)
        return job, True

    def delete(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.pop(job_id, None)
            # Another (newer) job may own the same <video_id>.mp4: leave it alone.
            shared = job is not None and any(j.path == job.path for j in self._jobs.values())
        if not job:
            return False
        job.cancelled = True  # a running download notices this and stops
        if not shared:
            self._remove_file(job)
        log.info("Job %s deleted", job.id)
        return True

    # --- internals ---------------------------------------------------------

    def _trim(self) -> None:
        """Forget the oldest finished jobs beyond MAX_JOBS_KEPT (files stay until cleanup)."""
        extra = len(self._jobs) - config.MAX_JOBS_KEPT
        for job_id in [j.id for j in self._jobs.values() if j.status in FINAL][:max(extra, 0)]:
            del self._jobs[job_id]

    @staticmethod
    def _remove_file(job: Job) -> None:
        if job.path and job.path.is_file():
            try:
                job.path.unlink()
            except OSError as e:
                log.warning("Could not delete %s: %s", job.path, e)

    def _run(self, job: Job) -> None:
        if job.cancelled:
            return
        job.status = "downloading"
        job.progress = 0.0
        log.info("Job %s downloading %s", job.id, job.url)

        def on_meta(info: dict) -> None:
            job.title = info.get("title")
            job.duration = info.get("duration")
            job.width = info.get("width")
            job.height = info.get("height")

        def on_progress(pct: float) -> None:
            if job.cancelled:
                raise Cancelled()
            job.progress = pct

        def on_processing() -> None:
            if job.cancelled:
                raise Cancelled()
            if job.status != "processing":
                job.status = "processing"
                job.progress = None

        try:
            result = media.download(job.url, on_meta=on_meta, on_progress=on_progress,
                                    on_processing=on_processing)
        except Cancelled:
            log.info("Job %s cancelled", job.id)
            return
        except yt_dlp.utils.DownloadError as e:
            cause = (getattr(e, "exc_info", None) or (None, None))[1]
            if job.cancelled or isinstance(cause, Cancelled):
                log.info("Job %s cancelled", job.id)
                return
            log.error("Job %s yt-dlp error: %s", job.id, e)
            self._fail(job, "download_failed",
                       f"Download failed: {clean_ytdlp_error(e)}. Updating yt-dlp often fixes this.")
            return
        except Exception as e:  # noqa: BLE001
            log.exception("Job %s failed unexpectedly", job.id)
            self._fail(job, "internal", f"Something went wrong in TubeGrab ({type(e).__name__}). Check its logs.")
            return

        job.path = result.path
        if job.cancelled:  # deleted while ffmpeg was finishing
            self._remove_file(job)
            return
        job.title = result.title
        job.duration = result.duration
        job.width, job.height = result.check.width, result.check.height
        job.filesize = result.size
        job.finished_at = now()
        job.progress = 100.0
        job.status = "done"
        log.info("Job %s done: %s", job.id, job.title)

    @staticmethod
    def _fail(job: Job, code: str, message: str) -> None:
        job.error_code = code
        job.error = message
        job.progress = None
        job.finished_at = now()
        job.status = "failed"
