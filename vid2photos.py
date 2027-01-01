#!/usr/bin/env python3
from concurrent.futures import ThreadPoolExecutor
import contextlib
import datetime
import fcntl
import http.client
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
import re
import shutil
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

BREW = os.environ.get("VID2PHOTOS_BIN", "/opt/homebrew/bin")
YTDLP = f"{BREW}/yt-dlp"
FFMPEG = f"{BREW}/ffmpeg"
FFPROBE = f"{BREW}/ffprobe"
PORT = int(os.environ.get("VID2PHOTOS_PORT", "7201"))
HOST = os.environ.get("VID2PHOTOS_HOST", "127.0.0.1")
TOKEN_FILE = os.path.expanduser(os.environ.get("VID2PHOTOS_TOKEN_FILE", "~/.config/vid2photos/token"))
MAX_HEIGHT = os.environ.get("VID2PHOTOS_MAX_HEIGHT", "1080")
# Put the post's link into served MP4s as their Photos caption, so a saved video
# stays traceable. Set VID2PHOTOS_EMBED_SOURCE=0 to serve files untouched.
EMBED_SOURCE = os.environ.get("VID2PHOTOS_EMBED_SOURCE", "1") != "0"
DL_TIMEOUT = 600  # seconds; a long YouTube video at 1080p fits comfortably
EMBED_TIMEOUT = 120  # seconds; a stream copy of a 2 GiB file takes a few
MAX_ITEMS = 35  # cap multi-item posts to keep response time and zip size bounded
MAX_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB ceiling per request to bound temp disk use

# Photos plays H.264/HEVC in MP4. Prefer avc1 so no transcode is needed; the
# post-download codec check below catches VP9/AV1 fallbacks and re-encodes them.
FORMAT = (
    f"bv*[ext=mp4][vcodec^=avc1][height<={MAX_HEIGHT}]+ba[ext=m4a]"
    f"/bv*[ext=mp4][height<={MAX_HEIGHT}]+ba[ext=m4a]"
    f"/b[ext=mp4][height<={MAX_HEIGHT}]/b"
)

PLAYABLE = {"h264", "hevc"}
PLAYABLE_AUDIO = {"aac", "mp3", "alac"}
PLAYABLE_H264_PIX_FMT = {"yuv420p", "yuvj420p"}
CONTENT_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".heic": "image/heic",
    ".mp4": "video/mp4",
}
TRAILING_PUNCT = ".,;:!?)]}>'\""
META_MEDIA_HOSTS = ("cdninstagram.com", "fbcdn.net")
THREADS_HOSTS = {"threads.com", "www.threads.com", "threads.net", "www.threads.net"}
INSTAGRAM_HOSTS = {"instagram.com", "www.instagram.com"}
X_HOSTS = {
    "x.com", "www.x.com", "mobile.x.com", "m.x.com",
    "twitter.com", "www.twitter.com", "mobile.twitter.com", "m.twitter.com",
}
# On these sites the path and these parameters identify a post; the rest is tracking.
POST_SITES = (
    "youtube.com", "youtu.be", "instagram.com", "threads.com", "threads.net", "facebook.com", "fb.watch",
    "x.com", "twitter.com", "tiktok.com", "pinterest.com", "pin.it", "bsky.app",
)
POST_QUERY_KEYS = {"v", "id", "fbid", "story_fbid"}
# Elsewhere a parameter may name the video, so drop only tracking and credentials.
PRIVATE_QUERY_KEY = re.compile(
    r"^utm_|clid$|^igsh|^(si|ref|ref_src|mc_eid|key|sid|jwt|e?mail)$|token|secret|passw|session|credential"
    r"|signature|api_?key|^x-amz-|(^|[_-])(sig|o?auth)($|[_-])", re.I)
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".avif")

_last_via = threading.local()


def ytdlp_bin():
    tools = os.environ.get("VID2PHOTOS_TOOLS")
    if tools:
        candidate = os.path.join(os.path.expanduser(tools), "yt-dlp")
        if os.access(candidate, os.X_OK):
            return candidate
    return YTDLP


def gallery_dl_bin():
    for folder in (os.environ.get("VID2PHOTOS_TOOLS"), BREW):
        if folder:
            candidate = os.path.join(os.path.expanduser(folder), "gallery-dl")
            if os.access(candidate, os.X_OK):
                return candidate
    return None


def read_token():
    try:
        with open(TOKEN_FILE) as f:
            token = f.read().strip()
            if not token:
                sys.exit("vid2photos: token file is empty")
            return token
    except OSError:
        sys.exit("vid2photos: token file unavailable; see README.md")


TOKEN = None  # Loaded only at startup, allowing offline imports and tests.


def log(msg):
    print(msg, flush=True)


def run(cmd, timeout=DL_TIMEOUT):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def friendly(error):
    """Replace yt-dlp's cookie instructions with what it means for the person."""
    if re.search(r"--cookies|authentication is required|login required", error, re.I):
        return "This post can't be read without an account: it is private, deleted, or the site wants a login."
    return error


def clean_url(url):
    url = url.strip()
    while url and url[-1] in TRAILING_PUNCT:
        if url[-1] == ")" and url.count("(") >= url.count(")"):
            break
        url = url[:-1]
    return url


def _is_mp4_format(fmt):
    try:
        brand = fmt.get("tags", {}).get("major_brand", "").strip()
        return "mp4" in fmt.get("format_name", "").split(",") and (
            brand.startswith("iso") or brand in {"mp41", "mp42", "avc1", "dash", "M4V", "MSNV"}
        )
    except AttributeError:
        return False


def is_mp4(path):
    p = run([FFPROBE, "-v", "error", "-show_entries",
             "format=format_name:format_tags=major_brand", "-of", "json", path], 60)
    if p.returncode != 0:
        return False
    try:
        return _is_mp4_format(json.loads(p.stdout).get("format", {}))
    except (ValueError, AttributeError):
        return False


def probe_media(path):
    """Return (mp4_ok, vcodec, vtag, pix_fmt, acodec) from one ffprobe call."""
    p = run([FFPROBE, "-v", "error", "-show_entries",
             "format=format_name:format_tags=major_brand:stream=codec_type,codec_name,codec_tag_string,pix_fmt",
             "-of", "json", path], 60)
    if p.returncode != 0:
        return False, "", "", "", ""
    try:
        data = json.loads(p.stdout)
    except ValueError:
        return False, "", "", "", ""
    mp4_ok = _is_mp4_format(data.get("format", {}))
    streams = data.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    return (
        mp4_ok,
        (v or {}).get("codec_name", ""),
        (v or {}).get("codec_tag_string", ""),
        (v or {}).get("pix_fmt", ""),
        (a or {}).get("codec_name", ""),
    )


def _unique_path(workdir, name):
    dest = os.path.join(workdir, name)
    if not os.path.exists(dest):
        return dest
    stem, ext = os.path.splitext(name)
    i = 1
    while True:
        cand = os.path.join(workdir, f"{stem}_{i}{ext}")
        if not os.path.exists(cand):
            return cand
        i += 1


class _NoVideoStream(RuntimeError):
    pass


def to_mp4(path, workdir):
    """Ensure a video file is a Photos-playable MP4."""
    mp4_ok, codec, vtag, pix_fmt, acodec = probe_media(path)
    if not codec:
        raise _NoVideoStream("no video stream found")

    out = path
    need_vencode = (
        codec not in PLAYABLE
        or (codec == "h264" and pix_fmt and pix_fmt not in PLAYABLE_H264_PIX_FMT)
    )
    if need_vencode:
        fixed = _unique_path(workdir, "fixed.mp4")
        p = run([FFMPEG, "-y", "-v", "error", "-i", out,
                 "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                 "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k",
                 "-movflags", "+faststart", fixed])
        if p.returncode != 0:
            raise RuntimeError(f"transcode failed ({codec}): {p.stderr.strip()[-300:]}")
        out = fixed
        if not is_mp4(out):
            raise RuntimeError("output is not a verified MP4 container")
    else:
        need_hvc1 = codec == "hevc" and vtag != "hvc1"
        need_aencode = bool(acodec) and acodec not in PLAYABLE_AUDIO
        need_remux = not mp4_ok
        if need_hvc1 or need_aencode or need_remux:
            fixed = _unique_path(workdir, "fixed.mp4")
            cmd = [FFMPEG, "-y", "-v", "error", "-i", out,
                   "-map", "0:v:0", "-map", "0:a:0?"]
            if need_aencode:
                cmd += ["-c:v", "copy"]
                if need_hvc1:
                    cmd += ["-tag:v", "hvc1"]
                cmd += ["-c:a", "aac", "-b:a", "160k"]
            elif need_hvc1:
                cmd += ["-c", "copy", "-tag:v", "hvc1"]
            else:
                cmd += ["-c", "copy"]
            cmd += ["-movflags", "+faststart", "-f", "mp4", fixed]
            p = run(cmd)
            if p.returncode != 0:
                raise RuntimeError("MP4 remux failed")
            out = fixed
            if not is_mp4(out):
                raise RuntimeError("output is not a verified MP4 container")
    return out


def _box(kind, *parts):
    body = b"".join(parts)
    return struct.pack(">I4s", 8 + len(body), kind) + body


def _add_photos_caption(path, caption):
    """Append a QuickTime description key, which Photos reads as the caption, to an MP4.

    ffmpeg cannot write it where Photos looks (moov/meta), and Photos ignores the
    box if it has the version field ISO files normally use. The index (moov)
    must be the last box, so growing it leaves every media offset valid.
    """
    meta = _box(
        b"meta",
        _box(b"hdlr", bytes(8), b"mdta", bytes(13)),
        _box(b"keys", struct.pack(">II", 0, 1), _box(b"mdta", b"com.apple.quicktime.description")),
        _box(b"ilst", _box(struct.pack(">I", 1),
                           _box(b"data", struct.pack(">II", 1, 0), caption.encode("utf-8")))),
    )
    with open(path, "r+b") as f:
        end = f.seek(0, os.SEEK_END)
        pos = size = 0
        kind = b""
        while pos + size < end:
            pos += size
            f.seek(pos)
            size, kind = struct.unpack(">I4s", f.read(8))
            if size == 1:
                size = struct.unpack(">Q", f.read(8))[0]
            if size < 8:
                raise ValueError("unexpected MP4 layout")
        if kind != b"moov" or pos + size != end:
            raise ValueError("unexpected MP4 layout")
        f.seek(end)
        f.write(meta)
        f.seek(pos)
        f.write(struct.pack(">I", size + len(meta)))


def source_link(url):
    """The post's link without login details, share tracking or signatures."""
    parsed = urllib.parse.urlsplit(clean_url(url))
    host = (parsed.hostname or "").lower()
    known = any(host == site or host.endswith("." + site) for site in POST_SITES)
    query = [
        (key, value) for key, value in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        if (key in POST_QUERY_KEYS if known else not PRIVATE_QUERY_KEY.search(key))
    ]
    return urllib.parse.urlunsplit((
        parsed.scheme, parsed.netloc.rpartition("@")[2], parsed.path, urllib.parse.urlencode(query), ""))


def embed_source_metadata(path, title, url):
    """Put the post's link (as the Photos caption) and title into an MP4, in place.

    Stream copy only. On any failure the file stays as it was: provenance is a
    nicety, never a reason to fail a download. Nothing is logged.
    """
    out = f"{path}.tagged"
    try:
        link = source_link(url)
        title = " ".join((title or "").split())[:200]
        tags = ["-metadata", f"comment={link}"]
        if title:
            tags += ["-metadata", f"title={title}"]
        # Keep what a plain copy drops: the creation date (-map_metadata 0)
        # and the Dolby Vision configuration (-strict unofficial).
        p = run([FFMPEG, "-y", "-v", "error", "-i", path,
                 "-map", "0:v:0", "-map", "0:a?", "-map_metadata", "0", "-c", "copy",
                 *tags, "-strict", "unofficial", "-f", "mp4", out], EMBED_TIMEOUT)
        if p.returncode == 0:
            _add_photos_caption(out, link)
            if is_mp4(out):
                os.replace(out, path)
    except (OSError, ValueError, struct.error, subprocess.SubprocessError):
        pass
    finally:
        with contextlib.suppress(OSError):
            os.unlink(out)


def safe_filename(title, default="video"):
    name = re.sub(r"[^\w\s.-]", "", title or "", flags=re.UNICODE).strip()
    name = re.sub(r"\s+", " ", name)[:80].strip(" .")
    return name or default


def content_disposition(filename):
    stem, ext = os.path.splitext(filename)
    ascii_stem = stem.encode("ascii", "ignore").decode("ascii").strip(" .")
    ascii_stem = re.sub(r'["\\\r\n]', "", ascii_stem) or "download"
    ascii_ext = ext.encode("ascii", "ignore").decode("ascii")
    ascii_name = f"{ascii_stem}{ascii_ext}"
    quoted = urllib.parse.quote(filename)
    return f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{quoted}'


def _is_meta_media_url(url):
    if not isinstance(url, str):
        return False
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and any(
        host == allowed or host.endswith("." + allowed) for allowed in META_MEDIA_HOSTS
    )


class _PageJSON(HTMLParser):
    def __init__(self):
        super().__init__()
        self.active = False
        self.parts = []
        self.documents = []

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            self.active = dict(attrs).get("type") == "application/json"
            self.parts = []

    def handle_data(self, data):
        if self.active:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self.active:
            try:
                self.documents.append(json.loads("".join(self.parts)))
            except ValueError:
                pass
            self.active = False


def _objects(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _objects(child)
    elif isinstance(value, list):
        for child in value:
            yield from _objects(child)


def _threads_posts(page, code):
    parser = _PageJSON()
    parser.feed(page)
    return [v for doc in parser.documents for v in _objects(doc)
            if v.get("code") == code and "media_type" in v]


def threads_media(page, code):
    """Select only the requested post, never a recommendation or reply."""
    posts = _threads_posts(page, code)
    for post in posts:
        media = [post] + (post.get("carousel_media") or [])
        videos = [v for item in media for v in (item.get("video_versions") or [])
                  if isinstance(v, dict) and _is_meta_media_url(v.get("url"))]
        if videos:
            best = max(videos, key=lambda v: (v.get("height") or 0, v.get("width") or 0))
            return best["url"]
    if posts:
        raise RuntimeError("Threads did not expose a downloadable video for this post. "
                           "If it quotes another video, open the original video post and share that link instead. "
                           "Private or unavailable attachments cannot be downloaded.")
    raise RuntimeError("Threads did not expose this post publicly. It may be private, deleted, "
                       "or temporarily unavailable; no unrelated video was downloaded.")


def threads_items(page, code):
    """Return ordered (kind, url) attachments for the exact Threads post."""
    posts = _threads_posts(page, code)
    for post in posts:
        carousel = post.get("carousel_media")
        attachments = carousel if carousel else [post]
        items = []
        for att in attachments:
            if not isinstance(att, dict):
                continue
            raw_videos = att.get("video_versions") or []
            if raw_videos or att.get("media_type") == 2:
                videos = [v for v in raw_videos
                          if isinstance(v, dict) and _is_meta_media_url(v.get("url"))]
                best = max(videos, key=lambda v: (v.get("height") or 0, v.get("width") or 0), default={})
                # Without a playable URL only its poster image is left: count it as missing.
                items.append(("video", best.get("url")))
                continue
            img_v2 = att.get("image_versions2")
            cands = (img_v2.get("candidates") if isinstance(img_v2, dict) else None) or []
            images = [c for c in cands if isinstance(c, dict) and _is_meta_media_url(c.get("url"))]
            if images:
                best = max(images, key=lambda c: ((c.get("width") or 0) * (c.get("height") or 0),
                                                  c.get("height") or 0, c.get("width") or 0))
                items.append(("image", best["url"]))
        if any(url for _, url in items):
            return items
    if posts:
        raise RuntimeError("This Threads post has no photo or video.")
    raise RuntimeError("Threads did not expose this post publicly. It may be private, deleted, "
                       "or temporarily unavailable; no unrelated media was downloaded.")


def threads_code(url):
    """Post code from a canonical Threads post URL, else None."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname not in THREADS_HOSTS:
        return None
    # Post pages may carry one more segment: /media or a slug of the post text.
    match = re.fullmatch(r"/(?:@[^/]+/post|t)/([A-Za-z0-9_-]+)(?:/[^/]*)?/?", parsed.path)
    return match.group(1) if match else None


def _fetch_threads_page(url, timeout=30):
    parsed = urllib.parse.urlsplit(url)
    clean = urllib.parse.urlunsplit(("https", "www.threads.com", parsed.path, "", ""))
    # The app's share sheet sends /share/<id>, which redirects to the post.
    is_share = re.fullmatch(r"/share/[A-Za-z0-9_-]+/?", parsed.path)
    if not is_share and not threads_code(clean):
        raise RuntimeError("This Threads link is not a post link. Open the post, tap Share, and try again.\n"
                           f"Link received: {clean}")
    request = urllib.request.Request(clean, headers={
        "User-Agent": "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            final = response.geturl()
            page = response.read(8 * 1024 * 1024 + 1)
    except (urllib.error.URLError, TimeoutError) as exc:
        raise RuntimeError("Could not read the public Threads post; please try again later.") from exc
    if len(page) > 8 * 1024 * 1024:
        raise RuntimeError("Threads returned an oversized page")
    code = threads_code(final if is_share else clean)
    if not code:
        raise RuntimeError("This Threads share link did not lead to a post. It may be expired, deleted, "
                           f"or a link to a profile.\nLink received: {clean}")
    return page.decode("utf-8", errors="replace"), code


def resolve_threads(url):
    parsed = urllib.parse.urlsplit(url)
    if parsed.hostname not in THREADS_HOSTS:
        return url
    page, code = _fetch_threads_page(url)
    return threads_media(page, code)


class _EmbedImageParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.src = None
        self.srcset = None

    def handle_starttag(self, tag, attrs):
        if tag != "img" or self.src is not None:
            return
        d = dict(attrs)
        classes = (d.get("class") or "").split()
        if "EmbeddedMediaImage" in classes:
            self.src = d.get("src") or ""
            self.srcset = d.get("srcset") or ""


def instagram_code(url):
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or (parsed.hostname or "").lower() not in INSTAGRAM_HOSTS:
        return None
    m = re.match(r"^(?:/(?!(?:p|reel|reels|tv|share)/)[A-Za-z0-9._]+)?/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)(?:/|$)",
                 parsed.path)
    return m.group(1) if m else None


def _is_instagram_post_url(url):
    parsed = urllib.parse.urlsplit(url)
    if (parsed.hostname or "").lower() not in INSTAGRAM_HOSTS:
        return False
    return parsed.path.startswith("/share/") or instagram_code(url) is not None


def instagram_items(page, code):
    """Parse Instagram embed HTML into ordered (kind, url) items, or None to fall back."""
    m = re.search(r'''data-media-type=["']([^"']+)["']''', page)
    if not m:
        return None
    media_type = m.group(1)

    if media_type == "GraphSidecar":
        decoder = json.JSONDecoder()
        pos = 0
        while True:
            idx = page.find('"contextJSON"', pos)
            if idx == -1:
                return None
            colon = page.find(":", idx + len('"contextJSON"'))
            if colon == -1:
                return None
            start = colon + 1
            while start < len(page) and page[start] in " \t\r\n":
                start += 1
            try:
                raw_str, end = decoder.raw_decode(page, start)
            except ValueError:
                pos = idx + 1
                continue
            pos = end
            if isinstance(raw_str, str):
                try:
                    ctx = json.loads(raw_str)
                except ValueError:
                    continue
            elif isinstance(raw_str, dict):
                ctx = raw_str
            else:
                continue
            for obj in _objects(ctx):
                if obj.get("shortcode") != code:
                    continue
                sidecar = obj.get("edge_sidecar_to_children")
                if not isinstance(sidecar, dict):
                    continue
                edges = sidecar.get("edges") or []
                items = []
                for edge in edges:
                    node = edge.get("node") if isinstance(edge, dict) else None
                    if not isinstance(node, dict):
                        continue
                    vurl = node.get("video_url")
                    durl = node.get("display_url")
                    if vurl or node.get("is_video"):
                        items.append(("video", vurl if _is_meta_media_url(vurl) else None))
                    else:
                        items.append(("image", durl if _is_meta_media_url(durl) else None))
                if any(url for _, url in items):
                    return items
        return None

    if media_type == "GraphImage":
        parser = _EmbedImageParser()
        parser.feed(page)
        best_url = None
        best_w = -1
        if parser.srcset:
            for raw_u, w in re.findall(r"(\S+)\s+(\d+)w", parser.srcset):
                u = raw_u.lstrip(",")
                if _is_meta_media_url(u) and int(w) > best_w:
                    best_w = int(w)
                    best_url = u
        if not best_url and parser.src and _is_meta_media_url(parser.src):
            best_url = parser.src
        return [("image", best_url)] if best_url else None

    return None


def _resolve_instagram(url, timeout=30):
    parsed = urllib.parse.urlsplit(url)
    code = instagram_code(url)
    if not code and parsed.path.startswith("/share/"):
        share_url = urllib.parse.urlunsplit(("https", "www.instagram.com", parsed.path, "", ""))
        req = urllib.request.Request(share_url, headers={"User-Agent": "Mozilla/5.0"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                code = instagram_code(resp.geturl())
        except (urllib.error.URLError, TimeoutError):
            return None
    if not code:
        return None
    # A full browser UA receives a login-gated embed without media data.
    embed_url = f"https://www.instagram.com/p/{code}/embed/captioned/"
    req = urllib.request.Request(embed_url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            page = resp.read(8 * 1024 * 1024 + 1)
    except (urllib.error.URLError, TimeoutError):
        return None
    if len(page) > 8 * 1024 * 1024:
        return None
    return instagram_items(page.decode("utf-8", errors="replace"), code)


def detect_media(path):
    """Return (kind, ext) from magic bytes, or None if unrecognised."""
    try:
        with open(path, "rb") as f:
            head = f.read(64)
    except OSError:
        return None
    if len(head) < 4:
        return None
    if head[:3] == b"\xff\xd8\xff":
        return ("image", ".jpg")
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return ("image", ".png")
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return ("image", ".gif")
    if len(head) >= 12 and head[:4] == b"RIFF":
        if head[8:12] == b"WEBP":
            return ("convert_image", ".webp")
        if head[8:12] == b"AVI ":
            return ("video", ".avi")
        return None
    if len(head) >= 12 and head[4:8] == b"ftyp":
        brand = head[8:12]
        box_size = min(int.from_bytes(head[:4], "big"), len(head))
        compat = {head[i:i + 4] for i in range(16, max(16, box_size - 3), 4)}
        if brand in {b"avif", b"avis"} or (brand in {b"mif1", b"msf1"} and (compat & {b"avif", b"avis"})):
            return ("convert_image", ".avif")
        if brand in {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"hevm", b"hevs", b"mif1", b"msf1"}:
            return ("image", ".heic")
        if brand in {b"M4A ", b"M4B ", b"M4P "}:
            return None
        return ("video", ".mp4")
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return ("video", ".mkv")
    if head[:4] == b"FLV\x01":
        return ("video", ".flv")
    if head[:4] == b"OggS":
        return ("video", ".ogv")
    return None


def _has_alpha(pix_fmt):
    if not pix_fmt:
        return False
    p = pix_fmt.lower()
    return (
        p.startswith(("rgba", "bgra", "argb", "abgr", "yuva", "gbra", "ya8", "ya16", "ayuv"))
        or p == "pal8"
    )


def _ensure_ext(path, ext, workdir):
    if path.lower().endswith(ext):
        return path
    stem = os.path.splitext(os.path.basename(path))[0]
    dest = _unique_path(workdir, stem + ext)
    os.replace(path, dest)
    return dest


def normalise_media(path, workdir):
    """Normalise a downloaded file for Photos; return path or None if dropped."""
    detected = detect_media(path)
    if not detected:
        return None
    kind, ext = detected
    if kind == "image":
        return _ensure_ext(path, ext, workdir)
    if kind == "convert_image":
        p = run([FFPROBE, "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=pix_fmt", "-of", "csv=p=0", path], 60)
        pix_fmt = p.stdout.strip().split("\n")[0] if p.returncode == 0 else ""
        if _has_alpha(pix_fmt):
            dest = _unique_path(workdir, "converted.png")
            cmd = [FFMPEG, "-y", "-v", "error", "-i", path, "-frames:v", "1", dest]
        else:
            dest = _unique_path(workdir, "converted.jpg")
            cmd = [FFMPEG, "-y", "-v", "error", "-i", path, "-frames:v", "1", "-q:v", "2", dest]
        conv = run(cmd)
        return dest if conv.returncode == 0 and os.path.exists(dest) else None
    if kind == "video":
        try:
            mp4_path = to_mp4(path, workdir)
        except _NoVideoStream:
            return None
        return _ensure_ext(mp4_path, ".mp4", workdir)
    return None


def _download_direct(items, workdir):
    capped = items[:MAX_ITEMS]
    expected = len(capped)
    deadline = time.monotonic() + DL_TIMEOUT
    budget_lock = threading.Lock()
    budget = {"bytes": 0}

    def dl_one(idx, media_url):
        if not media_url or not _is_meta_media_url(media_url):
            return None
        dest = os.path.join(workdir, f"raw_{idx:03d}")
        req = urllib.request.Request(media_url, headers={"User-Agent": "Mozilla/5.0"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                if not _is_meta_media_url(resp.geturl()):
                    return None
                length = resp.headers.get("Content-Length")
                received = 0
                with open(dest, "wb") as f:
                    while True:
                        if time.monotonic() > deadline:
                            raise TimeoutError
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        received += len(chunk)
                        with budget_lock:
                            if budget["bytes"] + len(chunk) > MAX_BYTES:
                                raise ValueError("max bytes exceeded")
                            budget["bytes"] += len(chunk)
                        f.write(chunk)
                # Sized reads end quietly when the connection drops early.
                if isinstance(length, str) and length.isdigit() and int(length) != received:
                    raise ValueError("incomplete download")
            return dest
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
            try:
                os.unlink(dest)
            except OSError:
                pass
            return None

    workers = min(4, max(1, len(capped)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(dl_one, idx, u) for idx, (_, u) in enumerate(capped)]
        raw_paths = [fut.result() for fut in futures]

    out = []
    total_bytes = 0
    for raw in raw_paths:
        if not raw:
            continue
        try:
            norm = normalise_media(raw, workdir)
        except RuntimeError:
            norm = None
        if not norm:
            continue
        size = os.path.getsize(norm)
        if total_bytes + size > MAX_BYTES:
            break
        total_bytes += size
        out.append(norm)
    if not out:
        raise RuntimeError("could not download any photo or video")
    return out, expected


def _gallery_dl_first(url):
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    path = parsed.path.lower()
    if host in X_HOSTS:
        return True
    if host in {"pin.it", "www.pin.it"} or re.fullmatch(r"(?:[a-z0-9-]+\.)?pinterest\.[a-z.]+", host):
        return True
    if host in {"bsky.app", "www.bsky.app"}:
        return True
    if (host == "tiktok.com" or host.endswith(".tiktok.com")) and "/photo/" in path:
        return True
    if any(path.endswith(ext) for ext in IMAGE_EXTS):
        return True
    return False


def _check_is_post(url):
    """A profile or feed link would make gallery-dl fetch someone's latest posts."""
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    if ((host in X_HOSTS and not re.search(r"/status(?:es)?/\d+", parsed.path))
            or (host in {"bsky.app", "www.bsky.app"} and "/post/" not in parsed.path)
            or (re.fullmatch(r"(?:[a-z0-9-]+\.)?pinterest\.[a-z.]+", host) and "/pin/" not in parsed.path)
            or (host in INSTAGRAM_HOSTS and not _is_instagram_post_url(url))):
        raise RuntimeError("This link is not a post. Open the post, tap Share, and try again.\n"
                           f"Link received: {url}")


def _is_known_image_only_url(url):
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    path = parsed.path.lower()
    if (host == "tiktok.com" or host.endswith(".tiktok.com")) and "/photo/" in path:
        return True
    return any(path.endswith(ext) for ext in IMAGE_EXTS)


def _fetch_gallery_dl(url, workdir):
    gdl = gallery_dl_bin()
    if not gdl:
        return None
    items_dir = os.path.join(workdir, "items")
    if os.path.exists(items_dir):
        shutil.rmtree(items_dir)
    os.makedirs(items_dir)
    cmd = [
        gdl, "--config-ignore", "--no-mtime",
        "-D", items_dir,
        "-f", "{num:?//>03}_{filename|id}.{extension}",
        "--range", f"1-{MAX_ITEMS}",
        url,
    ]
    p = run(cmd)
    items_real = os.path.realpath(items_dir)
    ordered = []
    seen = set()
    for line in p.stdout.splitlines():
        cand = line.strip()
        if cand.startswith("# "):
            cand = cand[2:].strip()
        if not cand:
            continue
        real = os.path.realpath(cand)
        if real.startswith(items_real + os.sep) and os.path.isfile(real) and real not in seen:
            seen.add(real)
            ordered.append(cand)
    for name in sorted(os.listdir(items_dir)):
        full = os.path.join(items_dir, name)
        real = os.path.realpath(full)
        if os.path.isfile(real) and real not in seen:
            seen.add(real)
            ordered.append(full)
    # A failed download leaves <name>.part behind; the first bytes look like a photo.
    ordered = [path for path in ordered if not path.endswith(".part")][:MAX_ITEMS]

    if not ordered:
        tail = "\n".join(p.stderr.strip().splitlines()[-3:])
        if p.returncode != 0:
            raise RuntimeError(f"gallery-dl failed:\n{tail}" if tail else "gallery-dl failed")
        raise RuntimeError("gallery-dl produced no files")

    out = []
    total_bytes = 0
    # gallery-dl logs one such line per file it could not fetch.
    missing = p.stderr.count("Failed to download")
    for raw in ordered:
        try:
            norm = normalise_media(raw, workdir)
        except RuntimeError:
            norm = None
        if not norm:
            if not raw.lower().endswith((".mp3", ".m4a", ".aac")):  # a slideshow's soundtrack is not an item
                missing += 1
            continue
        size = os.path.getsize(norm)
        if total_bytes + size > MAX_BYTES:
            raise RuntimeError("download exceeds 2 GiB limit")
        total_bytes += size
        out.append(norm)
    if not out:
        if p.returncode != 0:
            tail = "\n".join(p.stderr.strip().splitlines()[-3:])
            raise RuntimeError(f"gallery-dl failed:\n{tail}" if tail else "gallery-dl failed")
        raise RuntimeError("gallery-dl produced no supported photo or video")
    return out, len(out) + missing


def _ytdlp_items(url):
    """Post hosts can hold several videos; elsewhere a list link means a whole playlist."""
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    posts = host in X_HOSTS | INSTAGRAM_HOSTS or host == "fb.watch" or host.endswith("facebook.com")
    return f"1-{MAX_ITEMS}" if posts else "1"


def _fetch_ytdlp_v2(url, start, end, workdir):
    sub = tempfile.mkdtemp(prefix="ytdlp-", dir=workdir)
    title_path = os.path.join(sub, "title.txt")
    cmd = [
        ytdlp_bin(), "--no-playlist", "--no-progress",
        "--concurrent-fragments", "4",
        "--ffmpeg-location", os.path.dirname(FFMPEG),
        "-f", FORMAT,
        "--merge-output-format", "mp4",
        "--playlist-items", _ytdlp_items(url),
        "-o", os.path.join(sub, "out-%(autonumber)03d.%(ext)s"),
        "--print-to-file", "%(title)s", title_path,
    ]
    if start is not None or end is not None:
        section = f"*{start or 0}-{end if end is not None else 'inf'}"
        cmd += ["--download-sections", section, "--force-keyframes-at-cuts"]
    cmd.append(url)
    p = run(cmd)
    files = sorted(f for f in os.listdir(sub) if f.startswith("out-") and not f.endswith((".part", ".ytdl")))
    if not files:
        tail = "\n".join(p.stderr.strip().splitlines()[-3:])
        raise RuntimeError(f"yt-dlp failed:\n{tail}" if p.returncode != 0 else "yt-dlp produced no file")
    if p.returncode != 0 and len(files) == 1:
        # One file and an error is a failed merge or a cut-off download, not a partial post.
        tail = "\n".join(p.stderr.strip().splitlines()[-3:])
        raise RuntimeError(f"yt-dlp failed:\n{tail}")

    paths = []
    for name in files:
        norm = normalise_media(os.path.join(sub, name), workdir)
        if norm and norm.lower().endswith(".mp4"):
            paths.append(norm)
    if not paths:
        raise _NoVideoStream("yt-dlp produced no video stream")
    if sum(os.path.getsize(path) for path in paths) > MAX_BYTES:
        raise RuntimeError("download exceeds 2 GiB limit")

    try:
        with open(title_path) as f:
            title = f.read().strip().splitlines()[-1]
    except (OSError, IndexError):
        title = ""
    if title and (start is not None or end is not None):
        title += f" ({start or 0}s-{end if end is not None else 'end'}s)"
    return paths, title


def _fetch(url, start, end, workdir):
    """Return (paths_in_order, title, expected_count) for v2."""
    url = clean_url(url)
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    fallback_title = f"{host.removeprefix('www.')} post"
    _check_is_post(url)
    clipped = start is not None or end is not None

    if host in THREADS_HOSTS:
        page, code = _fetch_threads_page(url)
        items = threads_items(page, code)
        if clipped:
            if len(items) != 1 or items[0][0] != "video":
                raise RuntimeError("Clips work on single videos only")
            paths, title = _fetch_ytdlp_v2(items[0][1], start, end, workdir)
            _last_via.value = "threads"
            return paths, title or fallback_title, 1
        paths, expected = _download_direct(items, workdir)
        _last_via.value = "threads"
        return paths, fallback_title, expected

    if _is_instagram_post_url(url):
        # A reel is always one video, so the embed page would only cost time.
        is_reel = re.search(r"/(?:reels?|tv)/", parsed.path) and "/share/" not in parsed.path
        items = None if is_reel else _resolve_instagram(url)
        if items:
            if clipped:
                raise RuntimeError("Clips work on single videos only")
            paths, expected = _download_direct(items, workdir)
            _last_via.value = "instagram"
            return paths, fallback_title, expected
        paths, title = _fetch_ytdlp_v2(url, start, end, workdir)
        _last_via.value = "yt-dlp"
        return paths, title or fallback_title, len(paths)

    if clipped:
        if _is_known_image_only_url(url):
            raise RuntimeError("Clips work on single videos only")
        try:
            paths, title = _fetch_ytdlp_v2(url, start, end, workdir)
        except _NoVideoStream:
            raise RuntimeError("Clips work on single videos only")
        except RuntimeError as exc:
            if "no video" in str(exc).lower():
                raise RuntimeError("Clips work on single videos only") from exc
            raise
        _last_via.value = "yt-dlp"
        return paths, title or fallback_title, len(paths)

    if _gallery_dl_first(url):
        if gallery_dl_bin():
            try:
                paths, expected = _fetch_gallery_dl(url, workdir)
                _last_via.value = "gallery-dl"
                return paths, fallback_title, expected
            except RuntimeError as first_err:
                try:
                    paths, title = _fetch_ytdlp_v2(url, None, None, workdir)
                    _last_via.value = "yt-dlp"
                    return paths, title or fallback_title, len(paths)
                except RuntimeError:
                    raise first_err
        paths, title = _fetch_ytdlp_v2(url, None, None, workdir)
        _last_via.value = "yt-dlp"
        return paths, title or fallback_title, len(paths)

    try:
        paths, title = _fetch_ytdlp_v2(url, None, None, workdir)
        _last_via.value = "yt-dlp"
        return paths, title or fallback_title, len(paths)
    except RuntimeError as first_err:
        if gallery_dl_bin():
            try:
                paths, expected = _fetch_gallery_dl(url, workdir)
                _last_via.value = "gallery-dl"
                return paths, fallback_title, expected
            except RuntimeError:
                raise first_err
        raise first_err


def _probe_gallery_dl(url, timeout=60):
    gdl = gallery_dl_bin()
    if not gdl:
        raise RuntimeError("gallery-dl not installed")
    cmd = [gdl, "--config-ignore", "-g", "--range", f"1-{MAX_ITEMS}", url]
    p = run(cmd, timeout=timeout)
    urls = [line.strip() for line in p.stdout.splitlines()
            if line.strip().startswith(("http://", "https://"))]
    if urls and p.returncode == 0:
        return min(len(urls), MAX_ITEMS)
    tail = "\n".join(p.stderr.strip().splitlines()[-3:])
    raise RuntimeError(f"gallery-dl probe failed:\n{tail}" if tail else "gallery-dl probe returned no items")


def fetch(url, start, end, workdir):
    """_fetch, plus the post's link embedded in every MP4."""
    paths, title, expected = _fetch(url, start, end, workdir)
    if EMBED_SOURCE:
        host = (urllib.parse.urlsplit(clean_url(url)).hostname or "").lower()
        real_title = "" if title == f"{host.removeprefix('www.')} post" else title
        for path in paths:
            if path.lower().endswith(".mp4"):
                embed_source_metadata(path, real_title, url)
    return paths, title, expected


def _probe_ytdlp(url, timeout=60):
    cmd = [ytdlp_bin(), "--no-playlist", "--no-progress", "--simulate",
           "--playlist-items", "1", "-f", FORMAT, "--print", "%(vcodec)s", url]
    p = run(cmd, timeout=timeout)
    if p.returncode != 0:
        tail = "\n".join(p.stderr.strip().splitlines()[-3:])
        raise RuntimeError(f"yt-dlp probe failed:\n{tail}" if tail else "yt-dlp probe failed")
    lines = [line.strip().lower() for line in p.stdout.splitlines() if line.strip()]
    if all(line == "none" for line in lines):
        raise _NoVideoStream("yt-dlp probe returned no video stream")
    return 1


def probe(url, timeout=60):
    """Metadata-only check using fetch's routing. Return item count or raise."""
    url = clean_url(url)
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    net_timeout = min(30, timeout)

    if host in THREADS_HOSTS:
        page, code = _fetch_threads_page(url, timeout=net_timeout)
        items = threads_items(page, code)
        return min(len(items), MAX_ITEMS)

    if _is_instagram_post_url(url):
        items = _resolve_instagram(url, timeout=net_timeout)
        if items:
            return min(len(items), MAX_ITEMS)
        return _probe_ytdlp(url, timeout=timeout)

    if _gallery_dl_first(url):
        if gallery_dl_bin():
            try:
                return _probe_gallery_dl(url, timeout=timeout)
            except RuntimeError as first_err:
                try:
                    return _probe_ytdlp(url, timeout=timeout)
                except RuntimeError:
                    raise first_err
        return _probe_ytdlp(url, timeout=timeout)

    try:
        return _probe_ytdlp(url, timeout=timeout)
    except RuntimeError as first_err:
        if gallery_dl_bin():
            try:
                return _probe_gallery_dl(url, timeout=timeout)
            except RuntimeError:
                raise first_err
        raise first_err


def download(url, start, end, workdir):
    """Return (path, filename). Raises RuntimeError with a short message."""
    post_url = url
    url = resolve_threads(url)
    cmd = [ytdlp_bin(), "--no-playlist", "--no-progress", "-f", FORMAT,
           "--merge-output-format", "mp4",
           "-o", os.path.join(workdir, "out.%(ext)s"),
           "--print-to-file", "%(title)s", os.path.join(workdir, "title.txt")]
    if start is not None or end is not None:
        section = f"*{start or 0}-{end if end is not None else 'inf'}"
        cmd += ["--download-sections", section, "--force-keyframes-at-cuts"]
    cmd.append(url)
    p = run(cmd)
    if p.returncode != 0:
        tail = "\n".join(p.stderr.strip().splitlines()[-3:])
        raise RuntimeError(f"yt-dlp failed:\n{tail}")

    out = os.path.join(workdir, "out.mp4")
    if not os.path.exists(out):
        files = [f for f in os.listdir(workdir) if f.startswith("out.")]
        if not files:
            raise RuntimeError("yt-dlp produced no file")
        out = os.path.join(workdir, files[0])

    out = to_mp4(out, workdir)

    try:
        with open(os.path.join(workdir, "title.txt")) as f:
            title = f.read().strip().splitlines()[-1]
    except (OSError, IndexError):
        title = "video"
    suffix = ""
    if start is not None or end is not None:
        suffix = f" ({start or 0}s-{end if end is not None else 'end'}s)"
    if EMBED_SOURCE:
        # A resolved Threads link is a media address; its "title" is a file name.
        embed_source_metadata(out, title + suffix if url == post_url else "", post_url)
    return out, safe_filename(title + suffix) + ".mp4"


def parse_seconds(v):
    if v in (None, ""):
        return None
    try:
        n = float(v)
    except ValueError:
        raise ValueError(f"not a number of seconds: {v!r}")
    if not math.isfinite(n) or n < 0:
        raise ValueError("seconds must be finite and >= 0")
    return int(n) if n.is_integer() else n


def read_failures(path):
    entries = []
    if not path or not os.path.exists(path):
        return entries
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict) and isinstance(obj.get("url"), str):
                    entries.append(obj)
            except ValueError:
                continue
    return entries


def write_failures(path, entries):
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".failures-", dir=parent)
    try:
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            for item in entries:
                f.write(json.dumps(item, ensure_ascii=False) + "\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


@contextlib.contextmanager
def failures_lock(path):
    """The server and update_tools.py both rewrite this file."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path + ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def record_failure(url, error):
    raw_path = os.environ.get("VID2PHOTOS_FAILURES_FILE")
    if not raw_path:
        return
    path = os.path.expanduser(raw_path)
    try:
        now = datetime.datetime.now(datetime.timezone.utc)
        cutoff = now - datetime.timedelta(days=30)
        new_entry = {
            "time": now.isoformat().replace("+00:00", "Z"),
            "url": url,
            "error": str(error)[:300],
        }
        with failures_lock(path):
            kept = []
            for entry in read_failures(path):
                if entry.get("url") == url:
                    continue
                t_raw = entry.get("time", "")
                try:
                    t = datetime.datetime.fromisoformat(t_raw.replace("Z", "+00:00"))
                    if t.tzinfo is None:
                        t = t.replace(tzinfo=datetime.timezone.utc)
                except ValueError:
                    continue
                if t >= cutoff:
                    kept.append(entry)
            kept.append(new_entry)
            write_failures(path, kept[-50:])
    except Exception:
        pass


class Handler(BaseHTTPRequestHandler):
    server_version = "vid2photos/1"

    def log_message(self, fmt, *args):
        # BaseHTTPRequestHandler passes raw malformed request lines to this hook.
        # Suppress both access and parser-error details rather than risk tokens.
        pass

    def send_text(self, code, body):
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        if code >= 400:  # the Shortcut branches on this extension; see docs/shortcut.md
            self.send_header("Content-Disposition", 'attachment; filename="error.txt"')
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def authorized(self):
        # Header only: a token in the query string ends up in client history,
        # proxies and any access log along the way.
        auth = self.headers.get("Authorization", "")
        return bool(TOKEN) and auth.startswith("Bearer ") and auth[7:].strip() == TOKEN

    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        q = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)

        if parsed.path == "/health":
            return self.send_text(200, "ok\n")
        if parsed.path != "/dl":
            return self.send_text(404, "not found\n")
        if not self.authorized():
            return self.send_text(401, "unauthorized\n")

        v_param = q.get("v")
        if v_param is None:
            v2 = False
        elif v_param == ["2"]:
            v2 = True
        else:
            return self.send_text(400, "unsupported v parameter\n")

        raw_url = q.get("url", [""])[0]
        url = clean_url(raw_url) if v2 else raw_url.strip()
        try:
            valid = bool(re.match(r"^https?://", url) and urllib.parse.urlsplit(url).hostname)
        except ValueError:  # e.g. a malformed host; a traceback would print the link
            valid = False
        if not valid:
            log("bad url parameter")
            return self.send_text(400, "url must be an http(s) link\n")
        try:
            start, end = parse_seconds(q.get("s", [None])[0]), parse_seconds(q.get("e", [None])[0])
            if start is not None and end is not None and end <= start:
                raise ValueError("e must be greater than s")
        except ValueError as e:
            return self.send_text(400, f"{e}\n")

        if not v2:
            log("download requested")
            workdir = tempfile.mkdtemp(prefix="vid2photos-")
            try:
                try:
                    path, filename = download(url, start, end, workdir)
                except subprocess.TimeoutExpired:
                    return self.send_text(504, f"download exceeded {DL_TIMEOUT}s\n")
                except RuntimeError as e:
                    log("download failed")
                    return self.send_text(502, f"{e}\n")

                size = os.path.getsize(path)
                log(f"serving video ({size} bytes)")
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(size))
                self.send_header("Content-Disposition", "attachment; filename*=UTF-8''"
                                 + urllib.parse.quote(filename))
                self.end_headers()
                with open(path, "rb") as f:
                    shutil.copyfileobj(f, self.wfile, 1 << 20)
            except (BrokenPipeError, ConnectionResetError):
                log("client went away")
            finally:
                shutil.rmtree(workdir, ignore_errors=True)
            return

        t0 = time.monotonic()
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
        workdir = tempfile.mkdtemp(prefix="vid2photos-")
        try:
            _last_via.value = None
            try:
                paths, title, expected = fetch(url, start, end, workdir)
            except subprocess.TimeoutExpired:
                log(f"failed host={host} secs={time.monotonic() - t0:.1f}")
                record_failure(url, f"download exceeded {DL_TIMEOUT}s")
                return self.send_text(504, f"download exceeded {DL_TIMEOUT}s\n")
            except RuntimeError as e:
                log(f"failed host={host} secs={time.monotonic() - t0:.1f}")
                record_failure(url, str(e))
                return self.send_text(502, f"{friendly(str(e))}\n")
            except Exception as e:  # without an answer the Shortcut only shows a connection error
                log(f"failed host={host} secs={time.monotonic() - t0:.1f} bug={type(e).__name__}")
                record_failure(url, f"{type(e).__name__}: {e}")
                return self.send_text(502, f"Unexpected {type(e).__name__} on the server\n")

            via = _last_via.value or "yt-dlp"
            default_title = safe_filename(f"{host.removeprefix('www.')} post", default="post")
            base_title = safe_filename(title, default=default_title)
            if len(paths) == 1:
                serve_path = paths[0]
                ext = os.path.splitext(serve_path)[1].lower()
                ctype = CONTENT_TYPES.get(ext, "application/octet-stream")
                note = f" (1 of {expected} items)" if expected > 1 else ""
                filename = f"{base_title}{note}{ext}"
            else:
                serve_path = os.path.join(workdir, "bundle.zip")
                width = max(2, len(str(len(paths))))
                with zipfile.ZipFile(serve_path, "w", compression=zipfile.ZIP_STORED) as zf:
                    for idx, item_path in enumerate(paths, 1):
                        ext = os.path.splitext(item_path)[1].lower()
                        zf.write(item_path, arcname=f"{idx:0{width}d}{ext}")
                ctype = "application/zip"
                if expected > len(paths):
                    filename = f"{base_title} ({len(paths)} of {expected} items).zip"
                else:
                    filename = f"{base_title} ({len(paths)} items).zip"

            size = os.path.getsize(serve_path)
            log(f"done host={host} via={via} items={len(paths)}/{expected} bytes={size} secs={time.monotonic() - t0:.1f}")
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition", content_disposition(filename))
            self.end_headers()
            with open(serve_path, "rb") as f:
                shutil.copyfileobj(f, self.wfile, 1 << 20)
        except (BrokenPipeError, ConnectionResetError):
            log("client went away")
        finally:
            shutil.rmtree(workdir, ignore_errors=True)


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        # HTTPServer.server_bind calls socket.getfqdn() on the bind address; on
        # macOS that reverse lookup of 0.0.0.0 can hang for minutes, so the
        # agent sat with a socket in CLOSED state and never listened.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "vid2photos", self.server_address[1]


def main():
    global TOKEN
    TOKEN = read_token()
    for tool in (ytdlp_bin(), FFMPEG, FFPROBE):
        if not os.access(tool, os.X_OK):
            sys.exit(f"vid2photos: missing {tool}")
    httpd = Server((HOST, PORT), Handler)
    log(f"vid2photos listening on {HOST}:{PORT} (max height {MAX_HEIGHT})")
    httpd.serve_forever()


if __name__ == "__main__":
    main()
