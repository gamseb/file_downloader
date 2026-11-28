# Changes

## Security fixes

| Issue | Severity | Fix |
|---|---|---|
| `app.run(debug=True, host='0.0.0.0')`: the Werkzeug debugger gives anyone who can reach it a Python shell (RCE) | Critical | Debug mode off. Served by gunicorn in Docker. Dev server binds to 127.0.0.1. |
| SSRF: direct downloads could fetch `http://169.254.169.254/…`, `localhost`, LAN services, including through redirects, and the result was shared with everyone | Critical | Every connection checks that the resolved IP is public, then connects to that exact IP. This covers redirects and DNS rebinding. Proxies from the environment are ignored. LAN downloads are opt-in. |
| Stored XSS: filenames, video titles, errors and Real-Debrid links were inserted via `innerHTML`/`onclick`, including `javascript:` URLs | High | UI builds the DOM with `textContent` only. Only `https:` links are allowed. JS/CSS moved to static files. Strict CSP. |
| DNS rebinding / CSRF against the localhost-bound app (e.g. `POST /resume/<id>` as a plain form post) | Medium | `Host` allow-list (`ALLOWED_HOSTS`). Same-origin `Origin` check. JSON required for POST. |
| `X-Forwarded-For` trusted blindly, so IPs in log.csv could be spoofed | Low | `ProxyFix` only with `TRUST_PROXY_COUNT`. |
| Path trust: served and deleted file paths came straight from `index.json` | Medium | Every path must be inside `DOWNLOAD_FOLDER`. Job IDs and torrent IDs are validated. |
| Torrent ID interpolated into Real-Debrid API paths | Low | Strict `[A-Za-z0-9]` validation. |
| No limits: unlimited threads, file size and disk use | Medium | Concurrent download slots, active-job cap, `MAX_FILE_SIZE_MB`, `MIN_FREE_DISK_MB`, yt-dlp timeout, 64 KB request bodies. |
| Server file paths leaked in `/status` | Low | Public API returns only display fields. |
| CSV formula injection in log.csv; credentials in URLs logged | Low | Cells neutralised, `user:pass@` redacted. |
| Real-Debrid requests without timeouts (threads could hang forever) | Low | 30 s timeouts, 4xx treated as fatal. |
| yt-dlp could load a user config file (`--exec`) | Low | `--ignore-config`, `--` before the URL, child process gets no secrets in its env. |
| YouTube host check by regex prefix | Low | Exact host allow-list. |
| Docker: unrelated PyPI package `ffprobe` installed, app files owned by the runtime user, old vulnerable deps | Medium | Removed. Code owned by root. Read-only container, `cap_drop: ALL`, `no-new-privileges`. Updated Flask/Werkzeug/requests/yt-dlp. |
| No authentication option for exposed instances | - | Optional shared `ACCESS_PASSWORD` (basic auth). Still one shared pool. |

## Bug fixes

- Direct downloads: progress stayed at 0 % for normal (HTTP 200) responses. File size was only read for 206 responses.
- Direct downloads: resuming could corrupt files (unchecked `Content-Range`). A complete file got a 416 error. Dropped connections mid-transfer weren't resumed. The stall detector was dead code.
- Direct downloads: filename now comes from `Content-Disposition` or the final URL after redirects, and is sanitised (length, control/bidi characters, path separators).
- The UI never showed updated names. The list read `downloads[id]['filename']`, which was never updated, instead of the manager's name.
- YouTube: crashed with `NameError: clean_title` when metadata lookup returned fewer lines.
- YouTube: `best[...]` only picks pre-merged formats (≤360p on YouTube). It now selects up to 1080p video+audio and merges to MP4.
- YouTube: playlists/channels downloaded every video into the same file name. Now capped at `YTDLP_MAX_PLAYLIST_ITEMS`, one file each.
- YouTube: files were duplicated in the list after a restart. Progress values were fake (25/50/75). Real progress is parsed now.
- yt-dlp needs Deno plus `yt-dlp-ejs` for YouTube since late 2025. Both are in the image now.
- Deleting a running download didn't stop it (the thread kept writing to disk). Deletion now cancels it: the socket is closed or yt-dlp and ffmpeg are killed, then files are removed.
- Magnets: `/resume` and API polling looped forever on a deleted torrent. A torrent with zero usable links was marked "ready". Statuses `uploading`/`magnet_conversion` weren't handled.
- `index.json` was written non-atomically from many threads. A crash could corrupt it.
- The index was only loaded under `python app.py`, so it would never load under gunicorn.
- Invalid JSON bodies (`null`, lists) caused 500 errors.
- `/api/status` spawned `yt-dlp --version` on every page load. Now cached.
- docker-compose: the cache path was both an anonymous volume and a tmpfs. A missing `.env` file became a directory. The bind-mounted downloads folder wasn't writable by the container user.
- The `.env` placeholder value was treated as a real API key.
