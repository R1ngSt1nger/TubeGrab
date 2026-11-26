"""In-memory job store + background worker pool.

Jobs are lost on restart (by design: no database). At most MAX_CONCURRENT
downloads run at once; the rest wait as `queued`.
"""

from __future__ import annotations

import logging
import shutil
import time
import secrets
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import yt_dlp

from app import config, media
from app.errors import MediaError, classify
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
    # v1.1 clips, as asked for (None = not set)
    start_seconds: float | None = None
    end_seconds: float | None = None

    @property
    def clip(self) -> media.Clip:
        return media.Clip(self.start_seconds or 0.0, self.end_seconds)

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
            "start_seconds": self.start_seconds,
            "end_seconds": self.end_seconds,
            "created_at": iso(self.created_at),
            "finished_at": iso(self.finished_at),
            "expires_at": iso(self.expires_at),
        }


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

    def submit(self, video_id: str, start: float | None = None,
               end: float | None = None) -> tuple[Job, bool]:
        """Return (job, created). Re-uses a live job for the same video and clip."""
        clip = media.Clip(start or 0.0, end)
        with self._lock:
            for job in reversed(self._jobs.values()):
                if job.video_id != video_id or job.clip != clip or job.status == "failed":
                    continue
                if job.status != "done" or (job.path and job.path.is_file()):
                    return job, False
            job = Job(id=secrets.token_hex(5), url=canonical_url(video_id), video_id=video_id,
                      start_seconds=start, end_seconds=end)
            self._jobs[job.id] = job
            self._trim()
        log.info("Job %s queued for %s%s", job.id, job.url,
                 "" if clip.whole else f" (clip {clip.tag()})")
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

    def cleanup(self) -> None:
        """Delete expired files and forget expired jobs. Safe to call any time."""
        cutoff = now() - timedelta(seconds=config.RETENTION_SECONDS)
        expired: list[Job] = []
        with self._lock:
            for job in list(self._jobs.values()):
                if job.status in FINAL and job.finished_at and job.finished_at < cutoff:
                    expired.append(self._jobs.pop(job.id))
            live_paths = {j.path for j in self._jobs.values() if j.path}
        for job in expired:
            if job.path not in live_paths:
                self._remove_file(job)
            log.info("Job %s expired (%s)", job.id, job.status)

        # Files no job knows about (e.g. from before a restart), by age
        limit = time.time() - config.RETENTION_SECONDS
        for path in config.DOWNLOAD_DIR.iterdir():
            if path.name.startswith(".") or not path.is_file() or path in live_paths:
                continue
            try:
                if path.stat().st_mtime < limit:
                    path.unlink()
                    log.info("Removed old file %s", path.name)
            except OSError as e:
                log.warning("Could not remove %s: %s", path, e)

        # Abandoned temp folders (a crash mid-download); active ones are recent
        if config.TMP_DIR.is_dir():
            stale = time.time() - config.STALE_TMP_SECONDS
            for d in config.TMP_DIR.iterdir():
                try:
                    if d.stat().st_mtime < stale:
                        shutil.rmtree(d, ignore_errors=True)
                        log.info("Removed stale temp folder %s", d.name)
                except OSError:
                    pass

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
            if job.duration and not job.clip.whole:  # report the clip's length
                end = min(job.end_seconds or job.duration, job.duration)
                job.duration = max(round(end - (job.start_seconds or 0), 1), 0)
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
                                    on_processing=on_processing, clip=job.clip)
        except Cancelled:
            log.info("Job %s cancelled", job.id)
            return
        except MediaError as e:  # a limit (too long / too large / live)
            log.warning("Job %s rejected [%s]: %s", job.id, e.code, e.message)
            self._fail(job, e.code, e.message)
            return
        except yt_dlp.utils.DownloadError as e:
            # Exceptions raised in our hooks come back wrapped by yt-dlp
            cause = (getattr(e, "exc_info", None) or (None, None))[1]
            if job.cancelled or isinstance(cause, Cancelled):
                log.info("Job %s cancelled", job.id)
                return
            err = cause if isinstance(cause, MediaError) else classify(str(e))
            log.error("Job %s failed [%s]. yt-dlp said: %s", job.id, err.code, str(e).strip())
            if err.code in ("bot_check", "download_failed"):
                log.error("If this keeps happening, update yt-dlp: "
                          "docker compose build --pull && docker compose up -d")
            self._fail(job, err.code, err.message)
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
