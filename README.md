# File Downloader

A Flask web app that downloads files from several sources into a **shared pool**:
everyone who can open the app sees, downloads and can delete every file.

![img.png](images/img.png)

## Supported sources

- Direct HTTP/HTTPS links (resumable, with retries)
- YouTube, Vimeo and Stream.cz via yt-dlp, saved as MP4 **and** MP3
  (playlists/channels: the first `YTDLP_MAX_PLAYLIST_ITEMS` items)
- Magnet links via Real-Debrid

## Quick start with Docker

```bash
git clone <repository> && cd <directory>
mkdir -p downloads            # create it yourself so it is owned by your user
cp .env.example .env          # optional: add your Real-Debrid key etc.
docker compose up -d --build
```

Open <http://localhost:5000>.

The container runs as UID/GID 1000. If your user has another ID, build with
`APP_UID=$(id -u) APP_GID=$(id -g) docker compose up -d --build`.

Rebuild the image regularly (`docker compose build --pull`) to get a current
yt-dlp. YouTube changes often and old yt-dlp versions stop working.

## Exposing it beyond localhost

By default the port is bound to `127.0.0.1` only. If you want others to use it:

1. Put it behind a reverse proxy with HTTPS (Caddy, nginx, Traefik...).
2. Set `ACCESS_PASSWORD` in `.env`. Everybody shares this login.
3. Add your domain to `ALLOWED_HOSTS`, e.g. `localhost,127.0.0.1,::1,files.example.com`.
4. Set `TRUST_PROXY_COUNT=1` so `downloads/log.csv` records real client IPs.

Without a password, anyone who can reach the app can make your server download
anything (and use your Real-Debrid account).

## Configuration

All settings are environment variables (see `.env.example`):

| Variable | Default | Meaning |
|---|---|---|
| `REAL_DEBRID_API_KEY` | empty | Enables magnet links |
| `ACCESS_USERNAME` / `ACCESS_PASSWORD` | `downloader` / empty | Shared HTTP basic-auth login; empty password = no login |
| `ALLOWED_HOSTS` | `localhost,127.0.0.1,::1` | Accepted `Host` headers (DNS-rebinding protection); `*` disables |
| `TRUST_PROXY_COUNT` | `0` | Reverse proxies whose `X-Forwarded-*` headers are trusted |
| `ALLOW_PRIVATE_DESTINATIONS` | `false` | Allow direct downloads from LAN addresses. Loopback and link-local addresses stay blocked. |
| `MAX_CONCURRENT_DOWNLOADS` | `3` | Downloads that run at the same time; the rest wait in a queue |
| `MAX_ACTIVE_JOBS` | `25` | Maximum unfinished jobs; new ones are rejected above this |
| `MAX_FILE_SIZE_MB` | `20480` | Per-file size limit (`0` = unlimited) |
| `MIN_FREE_DISK_MB` | `1024` | Downloads stop when free space drops below this |
| `YTDLP_MAX_PLAYLIST_ITEMS` | `20` | Maximum items fetched from a playlist/channel |
| `YTDLP_TIMEOUT_MINUTES` | `180` | yt-dlp is killed after this long |

## Security notes

- Direct downloads can only reach public IP addresses. This is checked on every
  connection, including redirects, so the server can't be used to read internal
  services or cloud metadata (SSRF).
- The app runs under gunicorn with debug mode off, as a non-root user, in a
  read-only container with all capabilities dropped.
- Strict Content-Security-Policy. The UI never turns server data into HTML.
- State-changing requests need JSON and a same-origin `Origin` header.
- Files are only served or deleted from inside the downloads folder.

## Running without Docker (development)

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt     # plus ffmpeg and deno for yt-dlp
python app.py                       # listens on 127.0.0.1:5000
```

Tests (no network needed; they use a local test server and a fake yt-dlp):
`pip install pytest && python -m pytest tests`

Run **one** worker process only (`gunicorn -w 1 --threads 8 app:app`). Job state
is kept in memory and in `downloads/index.json`.
