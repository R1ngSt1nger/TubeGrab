"""Validate YouTube URLs and reduce them to a single video ID.

We never hand the user's raw URL to yt-dlp: it gets a canonical
https://www.youtube.com/watch?v=<id> built from the ID, so non-YouTube hosts
and playlists can't sneak through.
"""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")

# Hosts we accept (any subdomain of these: www., m., music. ...)
ALLOWED_DOMAINS = ("youtube.com", "youtube-nocookie.com")
SHORT_HOST = "youtu.be"

# Path styles that carry the ID: /shorts/<id>, /embed/<id>, /live/<id>, /v/<id>, /e/<id>
PATH_PREFIXES = ("shorts", "embed", "live", "v", "e")


class UrlError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _host_ok(host: str) -> bool:
    host = host.lower().rstrip(".")
    if host == SHORT_HOST or host == "www." + SHORT_HOST:
        return True
    return any(host == d or host.endswith("." + d) for d in ALLOWED_DOMAINS)


def parse_video_id(raw: str) -> str:
    """Return the 11-character video ID, or raise UrlError."""
    text = (raw or "").strip()
    if not text:
        raise UrlError("invalid_url", "Please paste a YouTube video link.")
    if "://" not in text:
        text = "https://" + text
    try:
        parts = urlsplit(text)
    except ValueError:
        raise UrlError("invalid_url", "Not a YouTube video URL.") from None
    if parts.scheme not in ("http", "https") or not parts.hostname or not _host_ok(parts.hostname):
        raise UrlError("invalid_url", "Not a YouTube video URL.")

    host = parts.hostname.lower()
    query = parse_qs(parts.query)
    segments = [s for s in parts.path.split("/") if s]

    candidate = None
    if host.endswith(SHORT_HOST):
        candidate = segments[0] if segments else None
    elif "v" in query:
        candidate = query["v"][0]
    elif len(segments) >= 2 and segments[0] in PATH_PREFIXES:
        candidate = segments[1]

    if candidate and VIDEO_ID_RE.match(candidate):
        return candidate
    if "list" in query:
        raise UrlError("playlist_only", "That's a playlist link. Paste the link to a single video.")
    raise UrlError("invalid_url", "Not a YouTube video URL.")


def canonical_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"
