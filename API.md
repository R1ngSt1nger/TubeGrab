# TubeGrab API (v1.1 contract)

This is the agreed interface between **TubeGrab** and **TopGreen**. TubeGrab builds to this contract, and the TopGreen integration codes against it. Interactive docs are also served at `/docs` once the service is running.

> Status: **v1.1 implemented** (clips: `start_seconds` and `end_seconds`). See [v1.1: clips](#v11-clips) below; everything marked *v1.1* belongs to it. TopGreen can check `GET /api/info` for `"clips": true`.

## Basics

- **Base URL from TopGreen:** `http://tubegrab:8000` (both containers on the Docker network `tubegrab_network`)
- **Base URL from the LAN:** `http://192.168.88.5:8090`
- **Not exposed to the internet.** It is not behind Pangolin and the router doesn't forward the port.
- All request and response bodies are JSON, except `/file`.
- Times are ISO 8601 with a timezone offset (Australia/Melbourne).

## Authentication (optional shared key)

- If TubeGrab's `API_KEY` env var is **set**, every `/api/*` request must send `X-API-Key: <key>`. A missing or wrong key gets `401` with `{"error_code": "unauthorized", ...}`.
- If `API_KEY` is **blank** (the default), no key is checked.
- **TopGreen should always send the header** when it has a key configured. A key that isn't required is simply ignored, so switching auth on later needs no code changes.
- `/health` never needs a key, so Docker healthchecks work.
- The web UI asks for the key once and stores it in a `tubegrab_key` cookie, which the API also accepts, so plain download links work in the browser.

## Downloads are jobs

A download can take a minute or more, so it's never done in a single request:

1. `POST /api/jobs` returns a job `id` straight away.
2. Poll `GET /api/jobs/{id}` (every 1 to 2 seconds) for status and progress.
3. When `status` is `done`, fetch the MP4 from `GET /api/jobs/{id}/file`. TopGreen **pulls** the file; TubeGrab never pushes.
4. `DELETE /api/jobs/{id}` once TopGreen has its own copy.

### Job statuses

| Status | Meaning |
|---|---|
| `queued` | Waiting for a download slot (at most `MAX_CONCURRENT` downloads at once, default 2) |
| `downloading` | Downloading from YouTube. `progress` goes from 0 to 100. |
| `processing` | Muxing or converting to MP4 with ffmpeg. `progress` is `null` because the time is unknown. |
| `done` | The MP4 is ready at `/file` |
| `failed` | It didn't work. See `error_code` and `error`. |

`done` and `failed` are final. A job never leaves them.

## Endpoints

### `GET /health`
`200 {"status": "ok", "version": "1.1", "yt_dlp_version": "2026.11.20"}`

### `GET /api/info`
Limits and versions, so TopGreen knows what to expect.
```json
{
  "max_height": 1080,
  "max_duration_seconds": 1800,
  "max_filesize_bytes": 1073741824,
  "retention_hours": 24,
  "max_concurrent": 2,
  "auth_required": false,
  "yt_dlp_version": "2026.11.20",
  "version": "1.1",
  "clips": true
}
```

### `POST /api/jobs`
Request: `{"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"}`

*v1.1:* optionally with a clip: `{"url": "...", "start_seconds": 75, "end_seconds": 110}`. See [v1.1: clips](#v11-clips).

- `202` returns the new job object (below), normally with `status: "queued"`.
- If the **same video** (same YouTube video ID, and *v1.1* the same `start_seconds` and `end_seconds`) already has a job that isn't `failed` and its file still exists, the **existing job** is returned with `200` instead of downloading it again. TopGreen can treat `200` and `202` the same.
- URL problems are rejected straight away with `400` and an error object. Examples: `invalid_url` for a non-YouTube URL, `playlist_only` for a playlist link with no video in it.
- A playlist URL that also points to a video (`watch?v=...&list=...`) downloads just that video.

### `GET /api/jobs/{id}`
`200` with the job object, or `404` with error code `not_found` (unknown ID, or deleted or expired).

```json
{
  "id": "3f9c2a7e1b",
  "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
  "video_id": "dQw4w9WgXcQ",
  "status": "downloading",
  "progress": 42.5,
  "title": "Video title",
  "duration_seconds": 213,
  "width": 1920,
  "height": 1080,
  "filesize_bytes": null,
  "file_url": null,
  "error_code": null,
  "error": null,
  "start_seconds": null,
  "end_seconds": null,
  "created_at": "2026-11-26T21:40:00+11:00",
  "finished_at": null,
  "expires_at": null
}
```
- `title`, `duration_seconds`, `width` and `height` are filled in as soon as they're known, usually by `downloading`.
- *v1.1:* `start_seconds` and `end_seconds` repeat the clip that was asked for (both `null` for a whole video, `end_seconds` `null` for "to the end"). For a clip, `duration_seconds` is the **clip's** length, not the whole video's.
- When `done`: `progress` is 100, and `filesize_bytes`, `file_url` (`/api/jobs/{id}/file`) and `expires_at` are set.
- When `failed`: `error_code` and `error` are set (see the error codes below).

### `GET /api/jobs/{id}/file`
- `200`, streamed, with `Content-Type: video/mp4` and `Content-Disposition: attachment; filename="<title>.mp4"`.
- Supports HTTP `Range` requests, so a browser can seek in it.
- Add `?inline=1` to get `Content-Disposition: inline`, which lets a browser play it in a tab.
- `409 not_ready` if the job isn't `done`. `404 not_found` if the ID is unknown or the file has expired.

### `DELETE /api/jobs/{id}`
Deletes the file and the job. Returns `204`, or `404` if the job doesn't exist (safe to ignore). If the job is still downloading, the download is cancelled.

### `GET /api/jobs`
Lists recent jobs, newest first: `{"jobs": [ ...job objects... ]}`. The manual web UI uses this.

## Errors

Every error, whether in an HTTP error response or on a `failed` job, has the same two fields:

- `error_code`: a stable value for TopGreen's code to check
- `error`: a short, human-readable message TopGreen can show the trainer as-is

HTTP errors return `{"error_code": "...", "error": "..."}`.

| `error_code` | Where | Example `error` message |
|---|---|---|
| `invalid_url` | POST 400 | Not a YouTube video URL. |
| `invalid_clip` | POST 400 (*v1.1*) | The end time must be after the start time. |
| `clip_out_of_range` | job (*v1.1*) | The start time (12:30) is after the end of the video (10:05). |
| `playlist_only` | POST 400 | That's a playlist link. Paste the link to a single video. |
| `bad_request` | POST 400 | Send JSON like {"url": "https://youtu.be/..."}. |
| `unauthorized` | any `/api` 401 | Missing or wrong API key. |
| `not_found` | 404 | No such job (it may have expired). |
| `not_ready` | `/file` 409 | The video isn't finished downloading yet. |
| `private` | job | This video is private. |
| `age_restricted` | job | This video is age-restricted, so it can't be downloaded. |
| `members_only` | job | This video is for channel members only. |
| `unavailable` | job | This video is unavailable or has been removed. |
| `geo_blocked` | job | This video isn't available in Australia. |
| `live` | job | Live streams and upcoming premieres can't be downloaded. |
| `too_long` | job | Video is too long (45 min). The limit is 30 min. (*v1.1:* for a clip, the clip's length is checked, not the whole video's.) |
| `too_large` | job | Video is too large (1.4 GB). The limit is 1 GB. |
| `bot_check` | job | YouTube is asking to confirm this isn't a bot. Try again later. If it keeps happening, the TubeGrab admin should update yt-dlp. |
| `download_failed` | job | Download failed: *(yt-dlp's message)*. Updating yt-dlp often fixes this. |
| `internal` | any | Something went wrong in TubeGrab. Check its logs. |

TopGreen should treat any **unknown** `error_code` like `download_failed` and show the `error` text.

## Output file guarantees

- MP4 container, **H.264 (avc1) video and AAC audio**. It never contains VP9, AV1 or Opus.
- Height at most `MAX_HEIGHT` (default 1080; 720 is used if 1080 H.264 isn't available).
- `+faststart` (moov atom at the front), so playback starts straight away when streamed.
- At most `MAX_FILESIZE_MB` (default 1024 MB). Duration at most `MAX_DURATION_MINUTES` (default 30).
- Finished files are deleted automatically after `RETENTION_HOURS` (default 24), or immediately on `DELETE`.
- Job history is kept in memory and is lost if TubeGrab restarts. After a restart, old job IDs return `404`, and TopGreen should treat that like an expired job.

## v1.1: clips

TopGreen lets a trainer choose the part of a video a question needs (for example 1:15 to 1:50). TubeGrab downloads **only that part**, so the download is quicker and the file TopGreen stores is smaller.

### Request

`POST /api/jobs` takes two optional fields as well as `url`:

| Field | Type | Meaning |
|---|---|---|
| `start_seconds` | number ≥ 0, or omitted/`null` | Where the clip starts. Omitted or `null` means 0. |
| `end_seconds` | number > `start_seconds`, or omitted/`null` | Where the clip ends. Omitted or `null` means the end of the video. |

- With neither field (or both `null`), it's a whole video, exactly as in v1. **TopGreen will always send both fields** (as `null` for a whole video), so a v1 TubeGrab that ignores them just downloads the whole video.
- Whole seconds are enough; decimals are accepted and rounded to the nearest 0.1 s.
- `400 invalid_clip` straight away if either is negative, not a number (a string like `"75"` counts as not a number), or `end_seconds` ≤ `start_seconds`.
- A `t=`/`start=` time in the pasted URL itself (`youtu.be/x?t=75`) is **ignored**; only the fields count.

### How to cut

- TubeGrab uses yt-dlp's `--download-sections "*START-END"` (with `inf` for "to the end"), so only that part is fetched, plus `--force-keyframes-at-cuts`, so the clip starts **exactly** at `start_seconds` rather than at the keyframe before it.
- With `--force-keyframes-at-cuts`, yt-dlp's ffmpeg run **re-encodes the whole clip** to H.264/AAC while it downloads (not just the parts around the cuts). That's quick for the short clips TopGreen uses, but a long clip takes longer than downloading the whole video would.
- The output guarantees below still hold for clips: H.264 + AAC MP4, `+faststart`, height at most `MAX_HEIGHT`, audio and video in sync and starting at time 0.
- If the clip goes past the end of the video, it stops at the end (not an error). If `start_seconds` is at or after the end, the job fails with `clip_out_of_range`.
- The `MAX_DURATION_MINUTES` limit applies to the **clip's** length, so a short clip from a long video is fine.
- For clips, the re-encoding happens during `downloading`, so `progress` rises more slowly. It's an **estimate** based on the expected clip size, because yt-dlp can't report an exact total for a section. `processing` afterwards is quick.

### Same-video reuse

A job is reused (`200`) only when the video ID **and** `start_seconds` **and** `end_seconds` all match (with `null` and 0 treated as the same start). Two different clips of the same video are two jobs and two files.

### Response

The job object gains `start_seconds` and `end_seconds` (as asked for, after rounding; `null` when not set). `duration_seconds` is the clip's length. The `/file` download's filename adds the times, such as `"<title> (1m15s-1m50s).mp4"` or `"<title> (1m15s-end).mp4"`.

### `GET /api/info`

Gains `"clips": true` (and `"version": "1.1"`) so TopGreen can tell a v1.1 TubeGrab from a v1 one and only offer clip saving when it's supported.

## Sample flow (curl)

```bash
B=http://tubegrab:8000            # or http://192.168.88.5:8090 from the LAN
H="X-API-Key: $TUBEGRAB_API_KEY"  # only needed if API_KEY is set

ID=$(curl -s -H "$H" -H 'Content-Type: application/json' \
  -d '{"url":"https://youtu.be/dQw4w9WgXcQ"}' $B/api/jobs | jq -r .id)
# v1.1, just 1:15 to 1:50:  -d '{"url":"https://youtu.be/dQw4w9WgXcQ","start_seconds":75,"end_seconds":110}'

curl -s -H "$H" $B/api/jobs/$ID | jq '{status, progress, error_code, error}'   # repeat until done/failed

curl -s -H "$H" -o video.mp4 $B/api/jobs/$ID/file
curl -s -H "$H" -X DELETE $B/api/jobs/$ID
```
