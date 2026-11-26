# Brief: TubeGrab — YouTube-to-MP4 downloader service

## 1. What this is and why

A small, self-hosted Docker service that downloads a YouTube video and saves it as an MP4 file.

**Why it exists:** I run **TopGreen**, a live quiz app (also built by Claude Code) that I use to train trainee train drivers. It runs in Docker on my home lab. The quiz is shown on a classroom TV and trainees play on iPads. My workplace's IT blocks YouTube embeds, so YouTube links in quiz questions won't play. The fix is to download the video, give the MP4 to TopGreen, and have TopGreen play it from its own server.

**Important design decision:** this is a **separate, purpose-built app**. It is not a feature inside TopGreen. TopGreen talks to it over a simple HTTP API. Keep the two apps decoupled.

## 2. How it gets used

1. **Automated (main use):** A TopGreen user pastes a YouTube link into a quiz question. TopGreen sends the URL to TubeGrab's API. TubeGrab downloads it and converts it to MP4. TopGreen then fetches the finished MP4 and stores it with the question.
2. **Manual (occasional):** I open a very basic web page, paste a YouTube URL and click Download. When it's done I get a link to save the MP4 to my PC.

## 3. Guiding principles

- **Simple above all.** No logins, no user accounts, no settings pages, no styling effort. A plain HTML page is fine. It doesn't need to look nice.
- **Fast and lightweight.** Small image, quick startup, few dependencies.
- **Does one job well.** Reliably turn a YouTube URL into an MP4 that plays in a browser on a TV.
- **No backups, no database.** Downloaded files are temporary working files.

## 4. Scope for v1

### Must have
- [ ] HTTP API to submit a YouTube URL, check its progress and fetch the finished MP4 (see section 6)
- [ ] Downloads run in the background, so API calls return straight away and never block until the download finishes
- [ ] Output is **MP4 with H.264 video and AAC audio**, so it plays in any browser, including the TV's (see section 7)
- [ ] A minimal web UI at `/`: a URL box, a Download button, a list of recent jobs with their status and a "Save MP4" link
- [ ] Health endpoint for Docker healthchecks
- [ ] Automatic cleanup of old files (see section 8)
- [ ] Runs with a single `docker compose up -d` on my home lab

### Out of scope (don't build)
- Authentication or user accounts
- Playlists, channels, batch downloads or audio-only modes (accept a single video URL only; if a playlist URL is pasted, download just the video it points to)
- A database (in-memory job tracking is fine; losing job history on restart is acceptable)
- Backups, cloud storage, transcoding presets or a quality picker UI
- Changes to TopGreen itself (see section 10; that's a separate follow-up)

## 5. Tech stack (suggested; Claude Code can choose sensible defaults)

- **Language/framework:** Python with FastAPI (or similarly lightweight). Python suits this because yt-dlp is a Python library and can be called directly instead of shelling out.
- **Downloader:** `yt-dlp`, the latest release
- **Muxing/conversion:** `ffmpeg`
- **JS runtime:** recent yt-dlp versions need an external JavaScript runtime (Deno is recommended) to handle YouTube properly. Check the current yt-dlp docs and include whatever it needs.
- **Base image:** slim Debian-based Python image. Keep the image as small as practical.
- **Job handling:** an in-process background worker/queue. Limit concurrent downloads (default 2) so the home lab box isn't swamped.

## 6. API (suggested shape; adjust if there's a good reason)

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/api/downloads` | Body `{"url": "https://youtube.com/..."}`. Returns `{"id": "...", "status": "queued"}` |
| `GET` | `/api/downloads/{id}` | Returns status (`queued`, `downloading`, `processing`, `done`, `error`), progress %, video title, duration, file size and error message if failed |
| `GET` | `/api/downloads/{id}/file` | Streams the finished MP4 (correct `Content-Type: video/mp4` and `Content-Disposition` with a sensible filename based on the video title) |
| `DELETE` | `/api/downloads/{id}` | Deletes the file and job (TopGreen can call this once it has copied the file) |
| `GET` | `/api/downloads` | Lists recent jobs (used by the manual UI) |
| `GET` | `/health` | Returns 200 when the service is up |

Notes:
- **TopGreen pulls the file over HTTP** (`/file` endpoint). No shared Docker volumes between the two apps, which keeps them decoupled.
- If the same URL is submitted again while its file still exists, return the existing job instead of downloading it again.
- Return clear, human-readable error messages: e.g. "Video is private", "Video is age-restricted", "Not a YouTube URL", "Video too long". TopGreen will show these to the user.
- Add a short `API.md` (or OpenAPI docs at `/docs`) so the TopGreen integration is easy later.

## 7. Video output requirements

- **Container/codecs:** MP4, H.264 (avc1) video and AAC audio. This combination plays everywhere. Avoid VP9/AV1/Opus in the final file.
- **Prefer no re-encoding:** pick YouTube's native H.264 and M4A streams where available and just mux them, which is fast. Only re-encode with ffmpeg as a fallback.
- **Resolution:** max **1080p** by default, configurable via an env var (e.g. `MAX_HEIGHT=1080`). 720p is an acceptable fallback.
- **Fast start:** move the MP4's moov atom to the front (`+faststart`) so it starts playing straight away when streamed.
- **Limits (configurable via env vars):** max video duration (default 30 min) and max file size (default 1 GB). Reject videos over the limit with a clear error.

## 8. Storage and cleanup

- Files are saved to a mounted volume (e.g. `./data/downloads`) so they survive container restarts.
- Auto-delete files older than **24 hours** (configurable, `RETENTION_HOURS`). TopGreen takes its own copy, so these are just temporary.
- Clean up partial or failed downloads.

## 9. Deployment and networking

- Runs on my **home lab**: an old Dell SFF PC running Ubuntu with Docker Compose. TopGreen already runs there in Docker.
- Provide: `Dockerfile`, `docker-compose.yml`, `.env.example` and a `README.md` with setup steps.
- **Security:** there's no auth, so **do not expose this to the internet.**
  - Put it on a Docker network TopGreen can reach (e.g. an external network called `topgreen-net` or similar; check how TopGreen's compose is set up and match it), so TopGreen calls it by service name, e.g. `http://tubegrab:8000`.
  - Publish the port to my LAN only, so I can use the manual UI from my PC (e.g. `http://<homelab-ip>:8090`).
  - Do **not** add it to my Pangolin reverse proxy.
  - Only accept URLs on YouTube domains (`youtube.com`, `youtu.be`, `m.youtube.com`, `youtube-nocookie.com`). Reject anything else.
- `restart: unless-stopped` and a Docker healthcheck.
- Run as a non-root user in the container.
- Timezone: `Australia/Melbourne`.

## 10. Integration with TopGreen (for later; not part of this build)

Once TubeGrab is working, TopGreen will be updated in a separate session to:
1. Detect a pasted YouTube URL in the question editor
2. `POST` it to TubeGrab and poll the status endpoint (show progress to the user)
3. When it's `done`, download the MP4 from `/file` into TopGreen's own media storage and attach it to the question
4. Call `DELETE` to tidy up

To make that follow-up easy, please write the API so it's predictable and documented, and include a sample `curl` workflow in the README.

## 11. Keeping it working

YouTube changes things regularly and breaks older yt-dlp versions. Please:
- Install yt-dlp so it's easy to update. A rebuild (`docker compose build --pull && docker compose up -d`) should grab the latest version.
- Document the "it stopped working → update yt-dlp" fix in the README.
- Log yt-dlp errors clearly (`docker compose logs` should make the cause obvious).

## 12. Done when…

- [ ] `docker compose up -d` starts the service cleanly on the home lab and the healthcheck passes
- [ ] Pasting a YouTube URL into the web UI downloads it, and I can save a working MP4 to my PC
- [ ] The full API flow works via `curl`: submit, poll, download the file, delete
- [ ] The MP4 plays in Chrome/Edge and starts instantly when streamed (H.264/AAC, faststart)
- [ ] Bad input fails gracefully with clear messages (non-YouTube URL, private video, too long)
- [ ] Old files are cleaned up automatically
- [ ] It's reachable from the TopGreen container by service name and from my LAN, but not from the internet
- [ ] The README covers setup, config env vars, the API, curl examples and how to update yt-dlp

## 13. How I like to work

- Ask me clarifying questions up front if anything's unclear.
- I prefer to test incrementally on the real home lab, so build it in small working steps I can try as we go (e.g. a single download via the UI first, then the API, then cleanup).
- Hand it over as a working, deployable package.
