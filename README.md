# TubeGrab

A small self-hosted service that downloads a YouTube video (or just a clip of it) and saves it as an MP4 (H.264 video + AAC audio, faststart) that plays in any browser.

**Version 1.1.** It adds clips: send `start_seconds` and `end_seconds` and only that part is downloaded.

It exists for **TopGreen**: work IT blocks YouTube embeds in the classroom, so TopGreen hands TubeGrab a YouTube link, TubeGrab downloads it, and TopGreen fetches the MP4 and plays it from its own server. There's also a basic web page for occasional manual downloads.

- No logins, no database. Jobs are kept in memory; downloaded files are temporary.
- Python + FastAPI, `yt-dlp` (with Deno for YouTube's JS challenges) and `ffmpeg`.
- **LAN only.** Not exposed to the internet and not behind Pangolin.

The TubeGrab ↔ TopGreen API contract is in **[API.md](API.md)**. Interactive docs are at `/docs` on the running service.

---

## Setup (home lab)

Requirements: Docker with Compose v2.24 or newer (`docker compose version`).

```bash
git clone <your-remote> tubegrab
cd tubegrab
cp .env.example .env        # optional, defaults are fine
docker compose up -d --build
docker compose ps           # wait for "(healthy)"
```

- Web page: **http://192.168.88.5:8090**
- From TopGreen's container: **http://tubegrab:8000**, once TopGreen joins the network (see below)

**Updating TubeGrab** after a `git push` from your PC:

```bash
git pull && docker compose up -d --build
```

**`data/downloads`** is part of the repo (it holds a `.gitkeep`), so it's owned by your user rather than root. The container runs as UID/GID 1000 and must be able to write there. If you ever get "Permission denied" in the logs, run `sudo chown -R 1000:1000 data`.

---

## Configuration (`.env`)

All of these are optional. The defaults are shown.

| Variable | Default | What it does |
|---|---|---|
| `HOST_PORT` | `8090` | LAN port for the web page and API |
| `BIND_IP` | `0.0.0.0` | Host address to listen on. Set `192.168.88.5` to listen on the LAN IP only. |
| `PUID` / `PGID` | `1000` | User and group the container runs as (must own `data/downloads`) |
| `MAX_HEIGHT` | `1080` | Highest resolution to download (e.g. `720`) |
| `MAX_DURATION_MINUTES` | `30` | Longer videos are rejected (`too_long`) |
| `MAX_FILESIZE_MB` | `1024` | Bigger downloads are rejected (`too_large`) |
| `MAX_CONCURRENT` | `2` | Downloads running at once; the rest wait as `queued` |
| `RETENTION_HOURS` | `24` | Finished files are deleted after this long. Fractions are allowed (`0.05` = 3 min) for testing. |
| `API_KEY` | *(blank)* | If set, `/api/*` requires the header `X-API-Key: <key>`. The web page asks for it once. |

After editing `.env`, run `docker compose up -d` to apply.

---

## Manual use (web page)

Open http://192.168.88.5:8090, paste a YouTube link and click **Download**.

To keep only part of the video, fill in **from** and/or **to** under the box, as `1:15` or `75` (seconds). Leave **to** empty to go to the end. The list shows the clip's times, and the saved file's name includes them, e.g. `Title (1m15s-1m50s).mp4`.

The list shows each job's progress. Once a job is done, use **Save MP4** to download the file or **Play** to watch it in the browser. Files are kept for `RETENTION_HOURS`, and the page shows when each one expires.

---

## API (summary)

Full details, every field and all error codes are in [API.md](API.md).

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/api/jobs` | `{"url": "..."}`, optionally with `"start_seconds"` and `"end_seconds"` for a clip. Returns the job (`202` if new, `200` if this video and clip already have a job) |
| `GET` | `/api/jobs/{id}` | Status: `queued`, `downloading` (with `progress` %), `processing`, `done` or `failed` (with `error_code` and `error`) |
| `GET` | `/api/jobs/{id}/file` | The MP4 (`video/mp4`, filename taken from the video title, supports Range requests) |
| `DELETE` | `/api/jobs/{id}` | Deletes the file and job, and cancels the download if it's still running |
| `GET` | `/api/jobs` | Recent jobs, newest first |
| `GET` | `/api/info` | Limits, version, yt-dlp version and `"clips": true` |
| `GET` | `/health` | `200 {"status":"ok"}` (never needs a key) |

### curl walkthrough

```bash
B=http://192.168.88.5:8090              # from TopGreen's container: http://tubegrab:8000
H="X-API-Key: $TUBEGRAB_API_KEY"        # only needed if API_KEY is set; harmless otherwise

# 1. Submit
ID=$(curl -s -H "$H" -H 'Content-Type: application/json' \
  -d '{"url":"https://www.youtube.com/watch?v=VIDEO_ID"}' $B/api/jobs | jq -r .id)
echo "job $ID"

# 2. Poll until done or failed
while :; do
  J=$(curl -s -H "$H" $B/api/jobs/$ID)
  S=$(echo "$J" | jq -r .status); echo "$S $(echo "$J" | jq -r '.progress // ""')"
  [ "$S" = done ] || [ "$S" = failed ] && break
  sleep 2
done
echo "$J" | jq '{title, duration_seconds, height, filesize_bytes, error_code, error}'

# (Clip instead: add the times, e.g. 1:15 to 1:50:
#   -d '{"url":"https://www.youtube.com/watch?v=VIDEO_ID","start_seconds":75,"end_seconds":110}' )

# 3. Download the MP4
curl -s -H "$H" -o video.mp4 $B/api/jobs/$ID/file

# 4. Tidy up
curl -s -H "$H" -X DELETE -o /dev/null -w '%{http_code}\n' $B/api/jobs/$ID    # 204
```

(`jq` is in Ubuntu's repositories: `sudo apt install jq`.)

---

## Connecting TopGreen

TubeGrab creates a private Docker network called **`tubegrab_network`**. TopGreen joins it as an *external* network, alongside its existing `pangolin_frontend` network. Nothing changes about how Pangolin reaches TopGreen.

Add this to TopGreen's `docker-compose.yml`:

```yaml
services:
  topgreen:                       # TopGreen's existing service
    networks:
      - pangolin_frontend         # keep what's already there
      - tubegrab_network          # add
    environment:
      TUBEGRAB_URL: http://tubegrab:8000
      # TUBEGRAB_API_KEY: ...     # only if you set API_KEY in TubeGrab's .env

networks:
  pangolin_frontend:
    external: true                # (as it is now)
  tubegrab_network:
    external: true                # add
```

Notes:

- **Start order:** TubeGrab creates the network, so run `docker compose up -d` for TubeGrab before TopGreen the first time. After a reboot, Docker brings both back up by itself.
- **Taking TubeGrab down:** `docker compose down` in TubeGrab can't remove the network while TopGreen is attached. You'll see a warning, which is harmless. Use `docker compose stop` or `restart` for day-to-day work.
- **Checking TopGreen can reach it** (from the home lab):

  ```bash
  # temporary container on the same network:
  docker run --rm --network tubegrab_network curlimages/curl -s http://tubegrab:8000/health
  # or from inside TopGreen's container, if it has curl or wget:
  docker exec <topgreen-container> wget -qO- http://tubegrab:8000/health
  ```

---

## Security

There's no login. TubeGrab must only be reachable from your LAN and from TopGreen:

- The port is published on the home lab (`8090`), but **the router does not forward it**. **Never add TubeGrab to Pangolin.**
- To be stricter, set `BIND_IP=192.168.88.5` so it only listens on the LAN address.
- Optionally set `API_KEY` so only TopGreen (and people you give the key to) can use the API.
- Only YouTube links are accepted (`youtube.com` and its subdomains, `youtu.be`, `youtube-nocookie.com`). Every link is reduced to its 11-character video ID before yt-dlp sees it. Playlist links download only the video they point to.
- The container runs as a non-root user.

**Check that it isn't reachable from the internet:** on your phone with Wi-Fi **off** (mobile data), open `http://<your-public-ip>:8090`. It should time out. To find your public IP, search "what is my IP" from the home lab or check the router.

---

## It stopped working (YouTube changed something)

YouTube changes things regularly, and older yt-dlp versions then fail. Typical signs are `download_failed` errors like "nsig extraction failed", "Requested format is not available" or "Sign in to confirm you're not a bot" (`bot_check`).

**Fix: rebuild to get the newest yt-dlp and Deno:**

```bash
cd ~/tubegrab        # wherever you cloned it
docker compose build --pull && docker compose up -d
curl -s http://192.168.88.5:8090/health      # shows the new yt-dlp version
```

The Dockerfile checks PyPI for the latest yt-dlp release on every build, so a rebuild always installs the newest one. You don't need `--no-cache`.

**See what went wrong:**

```bash
docker compose logs --tail 100 tubegrab
```

Each failure is logged as `Job <id> failed [<error_code>]. yt-dlp said: <original message>`, and suggests updating yt-dlp when that's the likely fix.

**`bot_check` keeps happening even after updating:** YouTube sometimes rate-limits home IPs. Waiting a few hours usually clears it. Signing in with YouTube cookies is deliberately not supported.

**Optional: update automatically every week** (e.g. Monday at 4 am). Run `crontab -e` and add:

```
0 4 * * 1 cd /home/<you>/tubegrab && docker compose build --pull -q && docker compose up -d >/dev/null 2>&1
```

---

## How it works

1. `POST /api/jobs` checks the URL, then queues a job. A worker pool runs at most `MAX_CONCURRENT` jobs at once.
2. yt-dlp reads the video's details first. Live streams, videos (or clips) over the duration limit, estimates over the size limit and clips that start after the video ends are rejected before anything downloads.
3. yt-dlp downloads YouTube's native **H.264 (avc1) + AAC (m4a)** streams at up to `MAX_HEIGHT`, into a private temp folder (`data/downloads/.tmp`). The size limit is also enforced while downloading.
4. ffmpeg copies those streams into an MP4 with `+faststart` (seconds, no quality loss). Only if YouTube offers no H.264 does it re-encode to H.264/AAC instead (slower).
   **Clips:** yt-dlp fetches only that section, and its ffmpeg run re-encodes the clip to H.264/AAC so it starts exactly at the requested time.
5. The finished file is moved to `data/downloads/<video_id>.mp4`, or `<video_id>_<start>-<end>.mp4` for a clip.
6. A cleanup thread deletes jobs and files after `RETENTION_HOURS`, plus files left from before a restart and abandoned temp folders.

Files:

| Path | What |
|---|---|
| `app/main.py` | HTTP routes, API key check, error format, cleanup timer |
| `app/jobs.py` | In-memory job store, worker pool, cleanup |
| `app/media.py` | yt-dlp download, progress, limits, ffmpeg/ffprobe |
| `app/urls.py` | YouTube URL validation → video ID |
| `app/errors.py` | yt-dlp error text → `error_code` + friendly message |
| `app/static/index.html` | The web page |
