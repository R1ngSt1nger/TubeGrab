"""Download a YouTube video and turn it into a browser-friendly MP4.

Pipeline:
  1. yt-dlp downloads into a private temp folder, preferring YouTube's native
     H.264 (avc1) video + AAC (m4a) audio so nothing needs re-encoding.
  2. ffprobe checks the codecs of what we got.
  3. ffmpeg writes the final <video_id>.mp4:
       - H.264 + AAC already  -> stream copy (remux, seconds)
       - anything else        -> re-encode to H.264/AAC (slow fallback)
     Either way with `-movflags +faststart` so playback starts straight away.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import struct
import subprocess
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import yt_dlp

from app.config import DOWNLOAD_DIR, MAX_DURATION_MINUTES, MAX_FILESIZE_MB, MAX_HEIGHT, TMP_DIR
from app.errors import MediaError, fmt_minutes, fmt_size

log = logging.getLogger("tubegrab.media")



@dataclass
class MediaCheck:
    video_codec: str | None
    audio_codec: str | None
    width: int | None
    height: int | None
    faststart: bool
    duration: float | None = None

    @property
    def browser_ok(self) -> bool:
        return self.video_codec == "h264" and self.audio_codec in ("aac", None)


@dataclass(frozen=True)
class Clip:
    """Part of a video to keep. end=None means "to the end"."""
    start: float = 0.0
    end: float | None = None

    @property
    def whole(self) -> bool:
        return not self.start and self.end is None

    def tag(self) -> str:
        """For file names: 75-110, 75-end, 75.5-110"""
        end = f"{self.end:g}" if self.end is not None else "end"
        return f"{self.start:g}-{end}"


@dataclass
class Result:
    video_id: str
    title: str
    duration: float | None
    path: Path
    size: int
    reencoded: bool
    check: MediaCheck


def format_selector(max_height: int) -> str:
    h = max_height
    return "/".join([
        # 1. Native H.264 + AAC, up to max height (YouTube offers avc1 up to 1080p)
        f"bv*[vcodec^=avc1][height<={h}]+ba[acodec^=mp4a]",
        # 2. Single progressive H.264/AAC file (usually 360p)
        f"b[vcodec^=avc1][acodec^=mp4a][height<={h}]",
        # 3. Anything up to max height -> re-encoded afterwards
        f"bv*[height<={h}]+ba",
        f"b[height<={h}]",
        # 4. Last resort: whatever exists (re-encoded, and scaled down)
        "bv*+ba/b",
    ])


def probe(path: Path) -> MediaCheck:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "stream=codec_type,codec_name,width,height:format=duration",
         "-of", "json", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout
    data = json.loads(out)
    streams = data.get("streams", [])
    try:
        duration = float(data.get("format", {}).get("duration"))
    except (TypeError, ValueError):
        duration = None
    v = next((s for s in streams if s.get("codec_type") == "video"), {})
    a = next((s for s in streams if s.get("codec_type") == "audio"), {})
    return MediaCheck(
        video_codec=v.get("codec_name"),
        audio_codec=a.get("codec_name"),
        width=v.get("width"),
        height=v.get("height"),
        faststart=has_faststart(path),
        duration=duration,
    )


def has_faststart(path: Path) -> bool:
    """True if the MP4's 'moov' box comes before 'mdat' (top-level boxes)."""
    try:
        with path.open("rb") as f:
            while True:
                header = f.read(8)
                if len(header) < 8:
                    return False
                size, box = struct.unpack(">I4s", header)
                if box == b"moov":
                    return True
                if box == b"mdat":
                    return False
                if size == 1:  # 64-bit size
                    size = struct.unpack(">Q", f.read(8))[0]
                    f.seek(size - 16, os.SEEK_CUR)
                elif size == 0:  # box runs to end of file
                    return False
                else:
                    f.seek(size - 8, os.SEEK_CUR)
    except OSError:
        return False


def run_ffmpeg(args: list[str]) -> None:
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", *args]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {proc.stderr.strip()[-500:]}")


def finalise(src: Path, dst: Path, max_height: int,
             force_reencode: bool = False) -> tuple[bool, MediaCheck]:
    """Write dst as faststart H.264/AAC MP4. Returns (reencoded, check-of-source)."""
    src_check = probe(src)
    log.info("Downloaded streams: video=%s audio=%s %sx%s",
             src_check.video_codec, src_check.audio_codec, src_check.width, src_check.height)

    if src_check.browser_ok and not force_reencode:
        # Already H.264/AAC: just remux with the moov atom at the front.
        run_ffmpeg(["-i", str(src), "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
                    "-avoid_negative_ts", "make_zero", "-movflags", "+faststart", str(dst)])
        return False, src_check

    log.warning("Not H.264/AAC, re-encoding (this is slower): video=%s audio=%s",
                src_check.video_codec, src_check.audio_codec)
    run_ffmpeg([
        "-i", str(src), "-map", "0:v:0", "-map", "0:a:0?",
        # Never upscale; cap height, keep even dimensions for H.264
        "-vf", f"scale=-2:'min({max_height},ih)'",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-profile:v", "high", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "160k", "-ac", "2",
        "-avoid_negative_ts", "make_zero", "-movflags", "+faststart", str(dst),
    ])
    return True, src_check


class Progress:
    """Turns yt-dlp's per-stream progress into one monotonic 0-100 figure.

    YouTube's best H.264 is usually two downloads (video, then audio). We weight
    each stream by its expected size so the bar doesn't jump back to 0 when the
    audio starts.
    """

    def __init__(self, requested: list[dict], on_progress: Callable[[float], None],
                 max_bytes: int | None = None, fraction: float = 1.0):
        # fraction < 1 for clips: only part of each stream is downloaded, all in
        # one ffmpeg run, so treat it as a single file of the combined size.
        self.single = fraction < 1.0
        sizes = [(f.get("filesize") or f.get("filesize_approx") or 0) * fraction for f in requested]
        self.expected = ([sum(sizes)] if self.single else sizes) or [0]
        self.on_progress = on_progress
        self.max_bytes = max_bytes
        self.done_files: dict[str, int] = {}
        self.bytes_per_file: dict[str, int] = {}
        self.last = 0.0

    def hook(self, d: dict) -> None:
        name = d.get("filename") or ""
        got = d.get("downloaded_bytes") or 0
        total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
        if self.single and not total:  # clip: estimate from the expected size
            total = int(self.expected[0])
        # Size limit, enforced while downloading (estimates can be missing or wrong)
        self.bytes_per_file[name] = max(got, total if d.get("status") == "finished" else 0)
        downloaded = sum(self.bytes_per_file.values())
        if self.max_bytes and downloaded > self.max_bytes:
            raise too_large(downloaded, self.max_bytes, partial=True)
        if d.get("status") == "finished":
            self.done_files[name] = 1
            got, total = 1, 1
        idx = len([n for n in self.done_files if n != name])  # streams finished before this one
        n = len(self.expected)
        frac = got / total if total else 0.0
        if all(self.expected):
            before = sum(self.expected[:idx])
            cur = self.expected[min(idx, n - 1)]
            pct = (before + frac * cur) / sum(self.expected) * 100
        else:
            pct = (min(idx, n - 1) + frac) / n * 100
        pct = min(max(pct, self.last), 99.0)  # monotonic; 100 only when finished
        if pct - self.last >= 0.5 or d.get("status") == "finished":
            self.last = pct
            self.on_progress(round(pct, 1))


class ClipWatcher(threading.Thread):
    """Progress, cancel and size limit for clips.

    yt-dlp hands a clip to ffmpeg and only reports progress once ffmpeg has
    finished, so we ask ffmpeg to write its own progress (-progress <file>) and
    read that here: percent = time encoded so far / clip length. If our hook
    raises (cancelled) or the clip grows past the size limit, we stop ffmpeg
    and keep the reason in .error for download() to raise.
    """

    def __init__(self, work: Path, length: float, on_progress: Callable[[float], None],
                 max_bytes: int | None = None, interval: float = 1.0):
        super().__init__(name="clip-progress", daemon=True)
        self.work, self.length, self.on_progress = work, length, on_progress
        self.max_bytes, self.interval = max_bytes, interval
        self.file = work / "ffmpeg-progress.txt"
        self.stop_event = threading.Event()
        self.error: BaseException | None = None
        self.last = 0.0

    def ffmpeg_args(self) -> list[str]:
        return ["-progress", str(self.file), "-nostats"]

    def seconds_done(self) -> float | None:
        try:
            with open(self.file, "rb") as f:
                f.seek(max(0, os.path.getsize(self.file) - 4096))
                tail = f.read().decode(errors="ignore")
        except OSError:
            return None
        found = re.findall(r"out_time_us=(\d+)", tail)
        return int(found[-1]) / 1_000_000 if found else None

    def check(self) -> None:
        if self.max_bytes:
            size = sum(p.stat().st_size for p in self.work.glob("source*") if p.is_file())
            if size > self.max_bytes:
                raise too_large(size, self.max_bytes, partial=True)
        done = self.seconds_done()
        if done is None or not self.length:
            return
        pct = min(max(done / self.length * 100, self.last), 99.0)
        if pct - self.last >= 0.5:
            self.last = pct
            self.on_progress(round(pct, 1))

    def run(self) -> None:
        while not self.stop_event.wait(self.interval):
            try:
                self.check()
            except BaseException as e:  # noqa: BLE001 - cancelled or too large
                self.error = e
                self.kill_ffmpeg()
                return

    def kill_ffmpeg(self) -> None:
        """Stop the ffmpeg yt-dlp started for this clip (found by our progress path)."""
        marker = str(self.file).encode()
        for pid_dir in Path("/proc").glob("[0-9]*"):
            try:
                if marker in (pid_dir / "cmdline").read_bytes():
                    os.kill(int(pid_dir.name), signal.SIGTERM)
            except (OSError, ValueError):
                continue

    def stop(self) -> None:
        self.stop_event.set()


def _noop(*_a, **_k) -> None:
    pass


def too_large(size: float, limit: int, partial: bool = False) -> MediaError:
    shown = f"over {fmt_size(size)}" if partial else fmt_size(size)
    return MediaError("too_large", f"Video is too large ({shown}). The limit is {fmt_size(limit)}.")


def fmt_clock(seconds: float) -> str:
    """75 -> '1:15', 3725 -> '1:02:05'"""
    t = int(round(seconds))
    h, m, sec = t // 3600, t // 60 % 60, t % 60
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def check_limits(info: dict, max_duration: int | None, max_bytes: int | None,
                 clip: Clip = Clip()) -> tuple[Clip, float]:
    """Reject before downloading anything, where the metadata lets us.

    Returns (clip with its end clamped to the video's length,
             fraction of the video that will be downloaded).
    """
    if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming", "post_live"):
        raise MediaError("live", "Live streams and upcoming premieres can't be downloaded.")
    duration = info.get("duration")

    fraction = 1.0
    length = duration
    if not clip.whole and duration:
        if clip.start >= duration:
            raise MediaError(
                "clip_out_of_range",
                f"The start time ({fmt_clock(clip.start)}) is after the end of the video "
                f"({fmt_clock(duration)}).")
        if clip.end is not None and clip.end >= duration:
            clip = Clip(clip.start, None)  # past the end: just stop at the end
        length = (clip.end if clip.end is not None else duration) - clip.start
        fraction = max(min(length / duration, 1.0), 0.0)

    if max_duration and length and length > max_duration:
        what = "Video" if clip.whole else "Clip"
        raise MediaError(
            "too_long",
            f"{what} is too long ({fmt_minutes(length)}). The limit is {fmt_minutes(max_duration)}.")
    requested = info.get("requested_formats") or [info]
    sizes = [f.get("filesize") or f.get("filesize_approx") for f in requested]
    if max_bytes and all(sizes) and sum(sizes) * fraction > max_bytes:
        raise MediaError(
            "too_large",
            f"Video is too large ({fmt_size(sum(sizes) * fraction)}). The limit is {fmt_size(max_bytes)}.")
    return clip, fraction


def download(
    url: str,
    max_height: int = MAX_HEIGHT,
    force_reencode: bool = False,
    on_meta: Callable[[dict], None] = _noop,
    on_progress: Callable[[float], None] = _noop,
    on_processing: Callable[[], None] = _noop,
    max_duration: int | None = MAX_DURATION_MINUTES * 60,
    max_bytes: int | None = MAX_FILESIZE_MB * 1024 * 1024,
    clip: Clip = Clip(),
) -> Result:
    """Download `url` (a canonical single-video URL) to DOWNLOAD_DIR/<id>.mp4.

    on_meta(info)     - called once metadata is known (title, duration, ...)
    on_progress(pct)  - download progress 0-99
    on_processing()   - download finished, ffmpeg muxing/converting now
    clip              - only download this part (start/end seconds)
    """
    # Private temp folder per download; removed afterwards whatever happens.
    work = TMP_DIR / uuid.uuid4().hex
    work.mkdir(parents=True)

    try:
        opts = {
            "outtmpl": str(work / "source.%(ext)s"),
            "format": format_selector(max_height),
            "merge_output_format": "mp4",
            "noplaylist": True,
            "quiet": True,
            "noprogress": True,
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            # Pass 1: metadata + format choice, no download yet.
            info = ydl.extract_info(url, download=False)
            on_meta(info)
            requested = info.get("requested_formats") or [info]
            log.info("yt-dlp picked format %s (%s), duration %ss", info.get("format_id"),
                     info.get("format"), info.get("duration"))
            clip, fraction = check_limits(info, max_duration, max_bytes, clip)

            watcher = None
            if not clip.whole:
                # Fetch only this section and cut exactly at the times. With
                # force_keyframes_at_cuts yt-dlp's ffmpeg run re-encodes the clip,
                # so tell it to produce H.264/AAC directly.
                end = clip.end if clip.end is not None else float("inf")
                ydl.params["download_ranges"] = yt_dlp.utils.download_range_func(None, [(clip.start, end)])
                ydl.params["force_keyframes_at_cuts"] = True
                duration = info.get("duration") or 0
                length = (clip.end if clip.end is not None else duration) - clip.start
                watcher = ClipWatcher(work, length, on_progress, max_bytes)
                ydl.params["external_downloader_args"] = {"ffmpeg_o": [
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-b:a", "160k", *watcher.ffmpeg_args(),
                ]}
                log.info("Clip %s (%.0f%% of the video)", clip.tag(), fraction * 100)

            # Pass 2: download what was chosen.
            progress = Progress(requested, on_progress, max_bytes, fraction)
            ydl.add_progress_hook(progress.hook)
            ydl.add_postprocessor_hook(lambda d: on_processing() if d.get("status") == "started" else None)
            if watcher:
                watcher.start()
            try:
                info = ydl.process_ie_result(info, download=True)
            except yt_dlp.utils.DownloadError:
                if watcher and watcher.error:  # we stopped ffmpeg: say why
                    raise watcher.error from None
                raise
            finally:
                if watcher:
                    watcher.stop()
        on_processing()
        video_id = info["id"]

        sources = [p for p in work.iterdir() if p.name.startswith("source.") and p.is_file()]
        if not sources:
            raise RuntimeError("yt-dlp finished but produced no file")
        src = max(sources, key=lambda p: p.stat().st_size)

        name = f"{video_id}.mp4" if clip.whole else f"{video_id}_{clip.tag()}.mp4"
        final = DOWNLOAD_DIR / name
        tmp_final = work / "final.mp4"
        reencoded, _ = finalise(src, tmp_final, max_height, force_reencode)
        if max_bytes and tmp_final.stat().st_size > max_bytes:  # e.g. after a re-encode
            raise too_large(tmp_final.stat().st_size, max_bytes)
        tmp_final.replace(final)  # same filesystem -> atomic

        check = probe(final)
        size = final.stat().st_size
        log.info("Saved %s: %s/%s %sx%s faststart=%s reencoded=%s %.1f MB",
                 final.name, check.video_codec, check.audio_codec, check.width, check.height,
                 check.faststart, reencoded, size / 1_000_000)
        return Result(
            video_id=video_id,
            title=info.get("title") or video_id,
            duration=(info.get("duration") if clip.whole
                      else round(check.duration, 1) if check.duration else None),
            path=final,
            size=size,
            reencoded=reencoded,
            check=check,
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)
