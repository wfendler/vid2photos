# vid2photos

A small Python HTTP service that downloads photos and videos from web posts and returns Photos-ready files for an Apple Shortcut to save to Photos. Optional start/end times produce a clip from a single video. The service does not import into Photos itself.

## Requirements

macOS, Python 3.10+, yt-dlp, and FFmpeg (including ffprobe). `gallery-dl` is optional and adds support for photo galleries and image-first hosts (X/Twitter, Pinterest, Bluesky, TikTok photo posts, direct image URLs). The server also runs on Linux; point `VID2PHOTOS_BIN` at one folder containing ffmpeg, ffprobe, and yt-dlp (symlinks are fine). Python uses only its standard library.

With Homebrew installed, install dependencies using `brew install python yt-dlp ffmpeg` (and optionally `brew install gallery-dl`). This repository does not install them automatically.

## Local setup

1. Clone or copy this project to a permanent folder.
2. Create your own random token locally, outside the repository. One option:

   ```sh
   mkdir -p "$HOME/.config/vid2photos"
   (umask 077; python3 -c 'import secrets; print(secrets.token_urlsafe(32))' > "$HOME/.config/vid2photos/token")
   ```

   Do not overwrite a token belonging to an existing installation. Never commit the token or a configured shortcut.
3. Run `python3 vid2photos.py`. It listens on `127.0.0.1:7201` by default. `curl http://127.0.0.1:7201/health` should return `ok`.
4. Follow [the Shortcut rebuild guide](docs/shortcut.md).

Configuration uses environment variables:

| Variable | Default | Purpose |
| --- | --- | --- |
| `VID2PHOTOS_BIN` | `/opt/homebrew/bin` | Folder containing `ffmpeg`, `ffprobe`, and fallback `yt-dlp` / `gallery-dl`; often `/usr/local/bin` on Intel Macs |
| `VID2PHOTOS_TOOLS` | *(unset)* | Optional folder (may be a symlink swapped at runtime, e.g. managed by `update_tools.py`) checked first for `yt-dlp` and `gallery-dl` |
| `VID2PHOTOS_HOST` | `127.0.0.1` | Listen address |
| `VID2PHOTOS_PORT` | `7201` | HTTP port |
| `VID2PHOTOS_TOKEN_FILE` | `~/.config/vid2photos/token` | Existing bearer token file |
| `VID2PHOTOS_MAX_HEIGHT` | `1080` | Preferred video download height |
| `VID2PHOTOS_EMBED_SOURCE` | `1` | Put the post's link and title into every MP4; `0` serves files untouched |
| `VID2PHOTOS_FAILURES_FILE` | *(unset)* | Optional path to a `0600` JSON-lines log of failed `v=2` requests (off by default; stores the requested URL and first 300 chars of the error, capped at 50 entries / 30 days) |
| `VID2PHOTOS_TOOLS_ROOT` | `~/.local/share/vid2photos` | Root directory for `update_tools.py` (`envs/` virtualenvs and `current` symlink) |
| `VID2PHOTOS_UV` | `/opt/homebrew/bin/uv` | `uv` executable used by `update_tools.py` |

A phone cannot reach the Mac's loopback address. For a trusted private network, deliberately configure an appropriate interface/listen address and put your own reachable server URL into the Shortcut. Plain HTTP does not encrypt the token or media. Do not expose this service directly to the public Internet. Authentication is a shared bearer token, without rate limiting; authenticated requests can make outbound requests through the configured downloaders. Only share access with trusted devices. Prefer an encrypted private connection or a properly configured HTTPS reverse proxy. No network, firewall, or access configuration is performed by this project.

## Routes

- `GET /health`: unauthenticated health response.
- `GET /dl?url=<percent-encoded-page-url>&v=2`: download every photo and video in a post.
  - One item returns the media file directly (`image/jpeg`, `image/png`, `image/gif`, `image/heic`, or `video/mp4`) with filename `<title>.<ext>`.
  - Multiple items return a flat uncompressed `application/zip` (`ZIP_STORED`) containing `01.<ext>`, `02.<ext>`, ... at the top level, with filename `<title> (<n> items).zip` or `<title> (<n> of <expected> items).zip` if some attachments failed.
  - Trailing prose punctuation is stripped from `url` (keeping a trailing `)` when balanced with `(`).
  - Caps: 35 items and 2 GiB per request.
  - Files are detected by magic bytes: JPEG, PNG, GIF, and HEIC pass through; WEBP and AVIF convert to JPEG (or PNG when alpha is present); videos are remuxed or transcoded to Photos-safe MP4 (H.264 `yuv420p`/`yuvj420p` or HEVC `hvc1`, with AAC/MP3/ALAC audio).
  - Logs record only the host, backend, item counts, byte size, and elapsed seconds—never the URL, title, or raw tool error text.
- `GET /dl?url=<percent-encoded-page-url>` (without `v`): single-video MP4 download returning `video/mp4`. Any other `v` value returns `400`.
- Add `s=<seconds>` and/or `e=<seconds>` for an optional clip. Values must be finite and nonnegative; end must exceed start when both are provided. Clips work on single videos only; images and multi-item posts return an error.
- Every MP4 carries the post's link as its Photos caption (shown in Info), plus `title` and `comment` tags for other players. The link is saved without login details, share tracking, or signatures. It is a stream copy that keeps the creation date, HDR, and audio tracks; if it fails, the file is served untouched. Photos and GIFs are not tagged. Anyone who receives the original file can read the link.
- Send `Authorization: Bearer YOUR_LOCAL_TOKEN`. The header is the only accepted credential; a `token` query parameter is ignored and the request gets `401`, so the token never lands in URLs, client history, or proxy logs.

Errors return plain text with filename `error.txt` (`400` invalid input, `401` authentication, `502` download/conversion failure, `504` timeout). Error details sent to the authenticated client may include upstream diagnostics. HTTP access/parser-error logging is suppressed. Temporary files are removed after the response; the client must save the returned media.

## Supported sources

Public posts work without login cookies across:

- **Videos and mixed posts**: YouTube, TikTok (videos and `/photo/` slideshows), Facebook reels/videos, Instagram (photos, carousels, reels, and `/share/...` links), Threads (photos, videos, carousels, and `/share/...` links), X/Twitter, Pinterest (`pinterest.*` and `pin.it`), Bluesky (`bsky.app`), direct image URLs, and other public sites supported by `yt-dlp` / `gallery-dl`.
- **Threads and Instagram**: Public Threads posts and Instagram photo/carousel embeds are resolved directly from first-party public page data with an HTTPS Meta CDN allowlist (`cdninstagram.com`, `fbcdn.net`); Instagram videos and reels use `yt-dlp`.
- **Not supported (login required)**: Reddit, private or followers-only posts, age-gated or authenticated content, DRM streams, and playlists are outside this project. Upstream sites can change their public formats at any time.

## Tool updates (`update_tools.py`)

`update_tools.py [--force] [--dry-run]` keeps `yt-dlp` and `gallery-dl` up to date in isolated `uv` virtualenvs under `VID2PHOTOS_TOOLS_ROOT/envs/<UTC timestamp>/`, pointing `VID2PHOTOS_TOOLS_ROOT/current` at the active env's `bin` folder (set `VID2PHOTOS_TOOLS` to that `current` symlink).

1. Compares PyPI's latest versions of `yt-dlp` and `gallery-dl` against `current`.
2. Builds a new Python 3.13 virtualenv with `yt-dlp[default,curl-cffi]` and `gallery-dl` when newer (or with `--force`, or if no `current` env exists).
3. Runs metadata-only canary probes from `canaries.json` through `vid2photos.probe()` in parallel (with one retry per failing source).
4. Atomically swaps `current` only if the candidate passes every source the previous env passed, then keeps the newest 2 envs inside `envs/`.
5. After a switch, replays eligible entries from `VID2PHOTOS_FAILURES_FILE` (skipping login/cookies/private errors), removes entries that now succeed, and prints per-host counts only (never URLs).

## Optional launchd service

Use [the template](launchd/org.example.vid2photos.plist.example) only after editing all placeholders for your machine. Use absolute paths; launchd does not expand `~` in argument/path fields. Save the configured copy outside this checkout, for example in `~/Library/LaunchAgents/org.example.vid2photos.plist`. Validate it with `plutil -lint PATH`, then load it with `launchctl bootstrap gui/$(id -u) PATH`. To stop it, use `launchctl bootout gui/$(id -u) PATH`.

Do not load a second service on the same port or replace an existing installation without planning that migration. The template deliberately uses a generic service label and loopback binding.

## Development

Run offline tests with `PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v`. They mock external programs and HTTP responses and neither contact a website nor start a listener.

See [public-source preparation notes](docs/provenance.md) for provenance details. Licensed under the [MIT License](LICENSE).
