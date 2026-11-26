# TubeGrab API (v1 contract)

This is the agreed interface between **TubeGrab** and **TopGreen**. TubeGrab builds to this contract, and the TopGreen integration codes against it. Interactive docs are also served at `/docs` once the service is running.

> Status: implemented in build step 3. Step 4 adds the YouTube-specific failure codes (`private`, `too_long`, `bot_check`, etc.). Until then those failures come back as `download_failed`.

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
`200 {"status": "ok", "yt_dlp_version": "2026.11.20"}`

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
  "yt_dlp_version": "2026.11.20"
}
```

### `POST /api/jobs`
Request: `{"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"}`

- `202` returns the new job object (below), normally with `status: "queued"`.
- If the **same video** (same YouTube video ID) already has a job that isn't `failed` and its file still exists, the **existing job** is returned with `200` instead of downloading it again. TopGreen can treat `200` and `202` the same.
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
  "created_at": "2026-11-26T21:40:00+11:00",
  "finished_at": null,
  "expires_at": null
}
```
- `title`, `duration_seconds`, `width` and `height` are filled in as soon as they're known, usually by `downloading`.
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
| `too_long` | job | Video is too long (45 min). The limit is 30 min. |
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

## Sample flow (curl)

```bash
B=http://tubegrab:8000            # or http://192.168.88.5:8090 from the LAN
H="X-API-Key: $TUBEGRAB_API_KEY"  # only needed if API_KEY is set

ID=$(curl -s -H "$H" -H 'Content-Type: application/json' \
  -d '{"url":"https://youtu.be/dQw4w9WgXcQ"}' $B/api/jobs | jq -r .id)

curl -s -H "$H" $B/api/jobs/$ID | jq '{status, progress, error_code, error}'   # repeat until done/failed

curl -s -H "$H" -o video.mp4 $B/api/jobs/$ID/file
curl -s -H "$H" -X DELETE $B/api/jobs/$ID
```
