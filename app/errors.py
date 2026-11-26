"""Turn failures into a stable error_code + a message TopGreen can show as-is."""

from __future__ import annotations

import re


class MediaError(Exception):
    """A failure with a known error_code (limits, classified yt-dlp errors)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


UPDATE_HINT = "If it keeps happening, the TubeGrab admin should update yt-dlp."

# Checked in order; first match wins. Patterns are matched against yt-dlp's
# lower-cased error text. (Note YouTube sometimes uses a curly apostrophe.)
RULES: list[tuple[str, str, str]] = [
    ("bot_check",
     r"not a bot|confirm you.?re not a bot|http error 429|too many requests|sign in to confirm(?! your age)",
     f"YouTube is asking to confirm this isn't a bot. Try again later. {UPDATE_HINT}"),
    ("age_restricted",
     r"confirm your age|age[- ]restricted|inappropriate for some users|age verification",
     "This video is age-restricted, so it can't be downloaded."),
    ("members_only",
     r"members[- ]only|join this channel|available to this channel.?s members|channel members",
     "This video is for channel members only."),
    ("private",
     r"private video|video is private",
     "This video is private."),
    ("live",
     r"live event will begin|premieres? in|is live|live stream|this live event|upcoming",
     "Live streams and upcoming premieres can't be downloaded."),
    ("geo_blocked",
     r"available in your country|blocked it in your country|geo.?restrict|from your location",
     "This video isn't available in Australia."),
    ("unavailable",
     r"video unavailable|has been removed|no longer available|account .* terminated|"
     r"does not exist|incomplete youtube id|copyright|video is not available|"
     r"video is no longer|this video has been",
     "This video is unavailable or has been removed."),
]


def clean_ytdlp_error(text: str) -> str:
    """'ERROR: [youtube] abc: Video unavailable' -> 'Video unavailable'."""
    msg = (text or "").strip()
    msg = re.sub(r"^ERROR:\s*", "", msg)
    msg = re.sub(r"^\[[^\]]+\]\s*[A-Za-z0-9_-]+:\s*", "", msg)
    return msg.splitlines()[0].strip() if msg else "unknown error"


def classify(text: str) -> MediaError:
    low = (text or "").lower()
    for code, pattern, message in RULES:
        if re.search(pattern, low):
            return MediaError(code, message)
    return MediaError(
        "download_failed",
        f"Download failed: {clean_ytdlp_error(text)}. Updating yt-dlp often fixes this.",
    )


def fmt_size(n: float) -> str:
    gb = n / (1024 ** 3)
    if gb >= 1:
        return f"{gb:.1f}".rstrip("0").rstrip(".") + " GB"
    return f"{n / (1024 ** 2):.0f} MB"


def fmt_minutes(seconds: float) -> str:
    return f"{round(seconds / 60)} min"
