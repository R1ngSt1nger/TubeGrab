# TubeGrab

A small self-hosted service that downloads a YouTube video as an MP4 (H.264 + AAC) so TopGreen can play it from its own server.

> Work in progress. This is **step 2**: health check plus a bare web page that downloads one video at a time as an H.264/AAC faststart MP4. The full README (API, curl examples, config) comes in step 6.
>
> The agreed TubeGrab <-> TopGreen interface is in [API.md](API.md).

## Deploy on the home lab

```bash
git clone <your-remote> tubegrab   # first time only
cd tubegrab
git pull                           # later updates
cp .env.example .env               # optional, defaults are fine
docker compose up -d --build
docker compose ps                  # wait for "healthy"
```

Open `http://192.168.88.5:8090`.

The `data/downloads` folder ships in the repo (with a `.gitkeep`) so it's owned by your user, not root. The container runs as UID/GID 1000 and must be able to write there.

## It stopped working (YouTube changed something)

Rebuild to pull the newest yt-dlp and Deno:

```bash
docker compose build --pull && docker compose up -d
```

Check `docker compose logs -f tubegrab` for the yt-dlp error.
