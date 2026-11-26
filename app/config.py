"""All settings come from environment variables (see .env.example)."""

import os
from pathlib import Path


def _int(name: str, default: int) -> int:
    value = os.environ.get(name, "").strip()
    return int(value) if value else default


def _float(name: str, default: float) -> float:
    value = os.environ.get(name, "").strip()
    return float(value) if value else default


DOWNLOAD_DIR = Path(os.environ.get("DOWNLOAD_DIR", "/data/downloads"))
TMP_DIR = DOWNLOAD_DIR / ".tmp"

MAX_HEIGHT = _int("MAX_HEIGHT", 1080)
MAX_CONCURRENT = max(1, _int("MAX_CONCURRENT", 2))
MAX_DURATION_MINUTES = _int("MAX_DURATION_MINUTES", 30)
MAX_FILESIZE_MB = _int("MAX_FILESIZE_MB", 1024)
# Fractions allowed for testing, e.g. 0.05 = 3 minutes
RETENTION_HOURS = _float("RETENTION_HOURS", 24)
RETENTION_SECONDS = RETENTION_HOURS * 3600
# How often the cleanup runs: every 10 min, or faster for short retention
CLEANUP_INTERVAL_SECONDS = max(30.0, min(600.0, RETENTION_SECONDS / 4))
# Temp folders older than this are abandoned downloads
STALE_TMP_SECONDS = 6 * 3600

# Optional shared key. Blank = no auth.
API_KEY = os.environ.get("API_KEY", "").strip()

# How many finished/failed jobs to remember for the list (in memory only)
MAX_JOBS_KEPT = 200
