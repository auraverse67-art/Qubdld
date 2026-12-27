import os
import re
import json
import time
import tempfile
import shutil
import socket
import ipaddress
from threading import Lock
from urllib.parse import urlparse, urljoin
from flask import Flask, request, jsonify, Response, send_file, after_this_request
import requests
from bs4 import BeautifulSoup

try:
    import yt_dlp
except ImportError:
    yt_dlp = None

try:
    import imageio_ffmpeg
    FFMPEG_PATH = imageio_ffmpeg.get_ffmpeg_exe()
except Exception:
    FFMPEG_PATH = None

try:
    from playwright.sync_api import sync_playwright
    PLAYWRIGHT_AVAILABLE = True
except Exception:
    PLAYWRIGHT_AVAILABLE = False

app = Flask(__name__)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Linux; Android 13; Pixel 7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Mobile Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://quibblesapp.com/",
}

MEDIA_EXT_REGEX = re.compile(
    r'https?://[^\s"\'<>\\]+?\.(?:mp4|m4v|webm|mov|m3u8|jpg|jpeg|png|webp)(?:\?[^\s"\'<>\\]*)?',
    re.IGNORECASE
)

AUTHOR_TIME_REGEX = re.compile(
    r'([@A-Za-z0-9_.-]{2,30})\s*[·•∙⋅]\s*\d+\s*[smhdw]\b'
)

AUTHOR_BLACKLIST = {
    "quibbles", "anonymous", "null", "undefined", "log", "save",
    "views", "votes", "likes", "comments", "share", "reply",
    "follow", "following", "followers", "post", "posts", "more",
    "user", "profile", "admin", "quibblesapp"
}

HEX_ID_RE = re.compile(r'^[a-f0-9]{16,}$', re.I)

_EXTRACT_CACHE = {}
_CACHE_TTL = 180
_cache_lock = Lock()


def is_bad_author(val):
    if not val:
        return True
    v = str(val).strip().lstrip("@")
    if not v or v.lower() in AUTHOR_BLACKLIST:
        return True
    if HEX_ID_RE.match(v):
        return True
    if re.match(r'^\d+$', v):
        return True
    if len(v) > 20 and not re.search(r'[_.\-]', v):
        return True
    return False


def cache_get(key):
    with _cache_lock:
        item = _EXTRACT_CACHE.get(key)
        if not item:
            return None
        ts, val = item
        if time.time() - ts > _CACHE_TTL:
            _EXTRACT_CACHE.pop(key, None)
            return None
        return val


def cache_set(key, val):
    with _cache_lock:
        if len(_EXTRACT_CACHE) > 200:
            try:
                oldest = min(_EXTRACT_CACHE.items(), key=lambda kv: kv[1][0])[0]
                _EXTRACT_CACHE.pop(oldest, None)
            except Exception:
                pass
        _EXTRACT_CACHE[key] = (time.time(), val)


@app.after_request
def add_cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS, HEAD"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Range"
    response.headers["Access-Control-Expose-Headers"] = (
        "Content-Length, Content-Range, Accept-Ranges, Content-Disposition, Content-Type, ETag"
    )
    return response


def is_safe_remote_url(url: str) -> bool:
    try:
        p = urlparse(url)
        if p.scheme not in ("http", "https"):
            return False
        host = p.hostname
        if not host:
            return False
        if host in ("localhost", "127.0.0.1", "::1") or host.endswith(".local"):
            return False
        infos = socket.getaddrinfo(host, None)
        for info in infos:
            ip_str = info[4][0]
            ip = ipaddress.ip_address(ip_str)
            if (not ip.is_global) or ip.is_multicast:
                return False
        return True
    except Exception:
        return False


def validate_post_url(url: str):
    p = urlparse(url.strip())
    host = (p.hostname or "").lower()
    if p.scheme not in ("http", "https"):
        return False
    if not (host == "quibblesapp.com" or host.endswith(".quibblesapp.com")):
        return False
    if not p.path.startswith("/post/"):
        return False
    return is_safe_remote_url(url)


def classify_media(url: str) -> str:
    clean = url.split("?")[0].lower()
    if clean.endswith((".mp4", ".m4v", ".webm", ".mov")):
        return "video"
    if clean.endswith(".m3u8"):
        return "hls"
    if clean.endswith((".jpg", ".jpeg", ".png", ".webp")):
        return "image"
    return "file"


def looks_like_avatar(url: str) -> bool:
    low = url.lower()
    return any(k in low for k in (
        "avatar", "/icons/", "icon-", "/communities/",
        "emoji", "favicon", "logo"
    ))


def walk_json_for_media(obj, found, depth=0):
    if depth > 12:
        return
    if isinstance(obj, str):
        s = obj.replace("\\/", "/")
        if s.startswith("http") and any(
            ext in s.split("?")[0].lower()
            for ext in (".mp4", ".m4v", ".webm", ".mov", ".m3u8", ".jpg", ".jpeg", ".png", ".webp")
        ):
            found.append(s)
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            if isinstance(v, str) and any(
                key in kl for key in ("video", "media", "file", "src", "url", "playback", "hls", "image")
            ):
                s = v.replace("\\/", "/")
                if s.startswith("http"):
                    found.append(s)
            walk_json_for_media(v, found, depth + 1)
    elif isinstance(obj, list):
        for item in obj:
            walk_json_for_media(item, found, depth + 1)


def extract_media_from_html(html: str, base_url: str):
    found = []
    soup = BeautifulSoup(html, "html.parser")

    meta_props = [
        "og:video", "og:video:url", "og:video:secure_url",
        "og:video:type", "og:image", "og:image:url",
        "og:image:secure_url", "twitter:image", "twitter:player:stream",
    ]
    for prop in meta_props:
        for tag in soup.find_all("meta"):
            key = (tag.get("property") or tag.get("name") or "").lower()
            if key == prop and tag.get("content"):
                found.append(tag["content"])

    for video in soup.find_all("video"):
        if video.get("src"):
            found.append(video["src"])
        if video.get("poster"):
            found.append(video["poster"])
        for source in video.find_all("source"):
            if source.get("src"):
                found.append(source["src"])

    for script in soup.find_all("script"):
        stype = (script.get("type") or "").lower()
        sid = (script.get("id") or "").lower()
        text = script.string or script.get_text() or ""
        if not text.strip():
            continue
        if "json" in stype or "next_data" in sid or "initial" in sid or "__next_f" in text:
            try:
                data = json.loads(text)
                walk_json_for_media(data, found)
            except Exception:
                pass

    unescaped = html.replace("\\/", "/").replace("\\u0026", "&")
    found.extend(MEDIA_EXT_REGEX.findall(unescaped))

    cleaned = []
    seen = set()
    for u in found:
        if not u:
            continue
        full = urljoin(base_url, u.strip())
        if not full.startswith(("http://", "https://")):
            continue
        if full in seen:
            continue
        seen.add(full)
        cleaned.append({
            "url": full,
            "type": classify_media(full),
            "avatar_like": looks_like_avatar(full),
        })

    non_avatar = [m for m in cleaned if not m["avatar_like"]]
    if non_avatar:
        cleaned = non_avatar

    order = {"video": 0, "hls": 0, "image": 1, "file": 2}
    cleaned.sort(key=lambda m: order.get(m["type"], 3))
    return cleaned


def extract_meta_info(html: str):
    soup = BeautifulSoup(html, "html.parser")
    title = ""
    desc = ""
    if soup.title and soup.title.string:
        title = soup.title.string.strip()
    for tag in soup.find_all("meta"):
        key = (tag.get("property") or tag.get("name") or "").lower()
        if key == "og:title" and tag.get("content"):
            title = tag["content"]
        if key in ("og:description", "description") and tag.get("content"):
            desc = tag["content"]
    return {"title": title, "description": desc}


# ---------------- THUMBNAIL (tied to current video's /derived/<id>/) ----------------

def extract_thumbnail_from_html(html: str, base_url: str, video_url: str = "") -> str:
    soup = BeautifulSoup(html, "html.parser")
    candidates = []

    mpid = re.search(r'/post/([a-zA-Z0-9]+)', base_url or "")
    post_id = mpid.group(1) if mpid else ""

    media_dir_id = ""
    if video_url:
        md = re.search(r'/derived/([a-f0-9]+)/', video_url, re.I)
        if md:
            media_dir_id = md.group(1)
    if not media_dir_id:
        md = re.search(r'/derived/([a-f0-9]+)/video-', html.replace("\\/", "/"), re.I)
        if md:
            media_dir_id = md.group(1)

    def add(u):
        if u and isinstance(u, str):
            full = urljoin(base_url, u.strip().replace("\\/", "/"))
            if full.startswith(("http://", "https://")) and full not in candidates:
                candidates.append(full)

    unescaped = html.replace("\\/", "/").replace("\\u0026", "&")

    # 1) Prefer files inside the same /derived/<media_dir_id>/ as the video
    if media_dir_id:
        for m in re.finditer(
            r'https?://[^\s"\'<>\\]+/derived/%s/[^\s"\'<>\\]+' % re.escape(media_dir_id),
            unescaped, re.I
        ):
            u = m.group(0)
            if re.search(r'\.(jpg|jpeg|png|webp)(\?|$)', u, re.I):
                add(u)

    # 2) Same post id folder
    if post_id:
        for m in re.finditer(
            r'https?://[^\s"\'<>\\]+/derived/%s/[^\s"\'<>\\]+' % re.escape(post_id),
            unescaped, re.I
        ):
            u = m.group(0)
            if re.search(r'\.(jpg|jpeg|png|webp)(\?|$)', u, re.I):
                add(u)

    # 3) JSON scripts (poster/thumbnail keys)
    for script in soup.find_all("script"):
        text = script.string or script.get_text() or ""
        if not text.strip():
            continue
        clean_text = text.replace("\\/", "/")
        if media_dir_id and media_dir_id in clean_text:
            for m in re.finditer(
                r'https?://[^\s"\'<>\\]+/derived/%s/[^\s"\'<>\\]+' % re.escape(media_dir_id),
                clean_text, re.I
            ):
                u = m.group(0)
                if re.search(r'\.(jpg|jpeg|png|webp)(\?|$)', u, re.I):
                    add(u)
        for key in ("poster", "thumbnail", "thumb", "posterUrl", "poster_url", "image", "cover"):
            for m in re.finditer(r'"%s"\s*:\s*"([^"]+)"' % key, text):
                add(m.group(1).replace("\\/", "/"))

    # 4) Any derived poster/thumb
    for m in re.finditer(
        r'https?://[^\s"\'<>\\]+/derived/[^\s"\'<>\\]+/(?:poster|thumb|thumbnail)[^\s"\'<>\\]*',
        unescaped, re.I
    ):
        add(m.group(0))

    # 5) <video poster="">
    for v in soup.find_all("video"):
        if v.get("poster"):
            add(v["poster"])

    # 6) og:image / twitter:image unless community icon
    for prop in ("og:image", "og:image:url", "og:image:secure_url", "twitter:image"):
        tag = soup.find("meta", property=prop) or soup.find("meta", attrs={"name": prop})
        if tag and tag.get("content"):
            u = tag["content"]
            if "/communities/" not in u and "icon-" not in u:
                add(u)

    # 7) Last resort non-avatar image
    if not candidates:
        for m in re.finditer(r'https?://[^\s"\'<>\\]+\.(?:jpg|jpeg|png|webp)(?:\?[^\s"\'<>\\]*)?', unescaped, re.I):
            u = m.group(0)
            if "/communities/" in u or "icon-" in u or "avatar" in u.lower():
                continue
            add(u)

    def score(u):
        low = u.lower()
        if media_dir_id and ("/derived/" + media_dir_id.lower() + "/") in low:
            return -3
        if post_id and ("/derived/" + post_id.lower() + "/") in low:
            return -2
        if "/derived/" in low and ("poster" in low or "thumb" in low):
            return 0
        if "/derived/" in low:
            return 1
        if "/communities/" in low or "icon-" in low:
            return 5
        if "avatar" in low:
            return 6
        return 3

    if not candidates:
        return ""
    candidates.sort(key=score)
    return candidates[0]


# ---------------- AUTHOR (visible text first, reject hex IDs) ----------------

def extract_author_from_text(text):
    if not text:
        return ""
    m = AUTHOR_TIME_REGEX.search(text)
    if m:
        val = m.group(1).strip().lstrip("@")
        if not is_bad_author(val):
            return "@" + val
    return ""


def extract_author_from_html(html: str, meta: dict):
    soup = BeautifulSoup(html, "html.parser")

    script_texts = []
    for script in soup.find_all("script"):
        t = script.string or script.get_text() or ""
        if t.strip():
            script_texts.append(t)

    # 1) profile links
    for a in soup.find_all("a", href=True):
        href = a["href"]
        m = re.search(r'/(?:@|u/|user/|profile/)([A-Za-z0-9_.-]{2,30})', href)
        if m and not is_bad_author(m.group(1)):
            return "@" + m.group(1)

    # 2) data attributes
    for tag in soup.find_all(attrs=True):
        for attr, val in tag.attrs.items():
            al = attr.lower()
            if al in ("data-author", "data-username", "data-user", "data-creator"):
                v = val if isinstance(val, str) else ""
                v = v.strip().lstrip("@")
                if not is_bad_author(v):
                    return "@" + v

    # 3) visible text FIRST ("jst_erl · 6h")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    visible = soup.get_text(" ", strip=True)
    found = extract_author_from_text(visible)
    if found:
        return found

    # 4) JSON scripts (reject hex IDs / long numeric)
    for text in script_texts:
        for key in ("author", "username", "handle", "creator", "user"):
            m = re.search(r'"%s"\s*:\s*"([@A-Za-z0-9_.-]{2,40})"' % key, text, re.I)
            if m:
                val = m.group(1).strip().lstrip("@")
                if not is_bad_author(val):
                    return "@" + val
        found = extract_author_from_text(text)
        if found:
            return found

    combined = (meta.get("description") or "") + " " + (meta.get("title") or "")
    found = extract_author_from_text(combined)
    if found:
        return found

    m = re.search(r'(?:by|posted by|author[: ]+)\s*@?([A-Za-z0-9_.-]{2,30})', combined, re.I)
    if m and not is_bad_author(m.group(1)):
        return "@" + m.group(1)

    return ""


# ---------------- PLAYWRIGHT FALLBACKS ----------------

def extract_media_with_playwright(post_url: str):
    if not PLAYWRIGHT_AVAILABLE:
        return [], "", ""

    captured = []
    body_text = ""
    rendered_html = ""
    state = {"found": False}

    def on_request(req):
        try:
            u = req.url
            low = u.split("?")[0].lower()
            rt = req.resource_type
            if rt == "media" or low.endswith((".mp4", ".m4v", ".webm", ".mov", ".m3u8")):
                if u not in captured:
                    captured.append(u)
                    state["found"] = True
        except Exception:
            pass

    def route_handler(route):
        try:
            rt = route.request.resource_type
            if rt in ("image", "font", "stylesheet", "media"):
                route.abort()
            else:
                route.continue_()
        except Exception:
            try:
                route.continue_()
            except Exception:
                pass

    js_has_video = """
    () => {
      const v = document.querySelector('video');
      if (!v) return false;
      if (v.currentSrc || v.src) return true;
      const s = v.querySelector('source');
      return !!(s && s.src);
    }
    """

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--single-process",
                    "--disable-gpu",
                    "--disable-extensions",
                    "--disable-background-networking",
                ],
            )
            ctx = browser.new_context(
                user_agent=HEADERS["User-Agent"],
                extra_http_headers={"Referer": "https://quibblesapp.com/"},
            )
            page = ctx.new_page()
            page.route("**/*", route_handler)
            page.on("request", on_request)

            page.goto(post_url, wait_until="domcontentloaded", timeout=20000)

            deadline = time.time() + 5.0
            while time.time() < deadline and not state["found"]:
                page.wait_for_timeout(120)
                try:
                    if page.evaluate(js_has_video):
                        state["found"] = True
                except Exception:
                    pass

            try:
                rendered_html = page.content() or ""
            except Exception:
                rendered_html = ""
            try:
                body_text = page.inner_text("body") or ""
            except Exception:
                body_text = ""

            browser.close()
    except Exception:
        pass

    results = []
    seen = set()
    for u in captured:
        if u in seen:
            continue
        seen.add(u)
        results.append({"url": u, "type": classify_media(u), "avatar_like": False})
    return results, body_text, rendered_html


def fetch_author_with_playwright(post_url: str) -> str:
    if not PLAYWRIGHT_AVAILABLE:
        return ""
    text = ""
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage", "--single-process", "--disable-gpu"],
            )
            ctx = browser.new_context(
                user_agent=HEADERS["User-Agent"],
                extra_http_headers={"Referer": "https://quibblesapp.com/"},
            )
            page = ctx.new_page()

            def route_handler(route):
                try:
                    if route.request.resource_type in ("image", "font", "stylesheet", "media"):
                        route.abort()
                    else:
                        route.continue_()
                except Exception:
                    pass

            page.route("**/*", route_handler)
            page.goto(post_url, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_timeout(1200)
            try:
                text = page.inner_text("body") or ""
            except Exception:
                text = ""
            browser.close()
    except Exception:
        pass
    return extract_author_from_text(text)


def try_ytdlp_info(post_url: str):
    if not yt_dlp:
        return []
    results = []
    opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "http_headers": HEADERS,
        "socket_timeout": 20,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(post_url, download=False)
        if not info:
            return []
        if "entries" in info:
            for e in info["entries"]:
                if e and e.get("url"):
                    results.append(e["url"])
        for fmt in info.get("formats", []) or []:
            if fmt.get("url"):
                results.append(fmt["url"])
        if info.get("url"):
            results.append(info["url"])
    except Exception:
        pass
    return results


# ---------------- ROUTES ----------------

@app.route("/")
def root():
    return jsonify({"status": "Quibbles Media Saver Backend is running", "ok": True})


@app.route("/healthz")
def healthz():
    return "ok", 200


@app.route("/api/extract", methods=["POST", "OPTIONS"])
def api_extract():
    if request.method == "OPTIONS":
        return "", 204

    t0 = time.time()
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()

    if not validate_post_url(url):
        return jsonify({
            "ok": False,
            "error": "Please enter a valid public link like https://quibblesapp.com/post/..."
        }), 400

    cached = cache_get(url)
    if cached:
        out = dict(cached)
        out["cached"] = True
        out["elapsed_ms"] = int((time.time() - t0) * 1000)
        return jsonify(out)

    try:
        r = requests.get(url, headers=HEADERS, timeout=15)
        r.raise_for_status()
        html = r.text
    except Exception as e:
        return jsonify({"ok": False, "error": f"Could not load page: {e}"}), 502

    media = extract_media_from_html(html, url)
    meta = extract_meta_info(html)
    author = extract_author_from_html(html, meta)

    def first_video_url(m_list):
        for m in m_list:
            if m.get("type") in ("video", "hls") and m.get("url"):
                return m["url"]
        return ""

    video_url = first_video_url(media)
    thumbnail = extract_thumbnail_from_html(html, url, video_url)

    has_video = any(m["type"] in ("video", "hls") for m in media)
    pw_text = ""

    if not has_video and PLAYWRIGHT_AVAILABLE:
        pw_media, pw_text, pw_html = extract_media_with_playwright(url)
        seen = {m["url"] for m in media}
        for m in pw_media:
            if m["url"] not in seen:
                seen.add(m["url"])
                media.append(m)
        if pw_html:
            for m in extract_media_from_html(pw_html, url):
                if m["url"] not in seen:
                    seen.add(m["url"])
                    media.append(m)
            pw_meta = extract_meta_info(pw_html)
            if not meta.get("title") and pw_meta.get("title"):
                meta["title"] = pw_meta["title"]
            if not meta.get("description") and pw_meta.get("description"):
                meta["description"] = pw_meta["description"]
            video_url = first_video_url(media) or video_url
            better_thumb = extract_thumbnail_from_html(pw_html, url, video_url)
            if better_thumb:
                thumbnail = better_thumb
        has_video = any(m["type"] in ("video", "hls") for m in media)

    if not has_video:
        seen = {m["url"] for m in media}
        for u in try_ytdlp_info(url):
            if u not in seen:
                seen.add(u)
                media.append({"url": u, "type": classify_media(u), "avatar_like": False})

    if not author and pw_text:
        author = extract_author_from_text(pw_text)
    if not author and PLAYWRIGHT_AVAILABLE:
        author = fetch_author_with_playwright(url)

    order = {"video": 0, "hls": 0, "image": 1, "file": 2}
    media.sort(key=lambda m: order.get(m["type"], 3))
    has_hls = any(m["type"] == "hls" for m in media)

    result = {
        "ok": True,
        "post_url": url,
        "title": meta.get("title", ""),
        "description": meta.get("description", ""),
        "author": author,
        "thumbnail": thumbnail,
        "media": media,
        "has_hls": has_hls,
        "ffmpeg_available": bool(FFMPEG_PATH),
        "playwright_available": PLAYWRIGHT_AVAILABLE,
    }
    cache_set(url, result)

    out = dict(result)
    out["elapsed_ms"] = int((time.time() - t0) * 1000)
    return jsonify(out)


# ---------- RESUME-CAPABLE DOWNLOAD + PROXY ----------

def stream_upstream(media_url: str, as_attachment: bool, filename: str):
    req_headers = dict(HEADERS)
    client_range = request.headers.get("Range")
    if client_range:
        req_headers["Range"] = client_range

    upstream = requests.get(
        media_url,
        headers=req_headers,
        stream=True,
        timeout=(15, 60),
        allow_redirects=True,
    )
    upstream.raise_for_status()

    status = upstream.status_code
    content_type = upstream.headers.get("Content-Type", "application/octet-stream")
    content_length = upstream.headers.get("Content-Length")
    content_range = upstream.headers.get("Content-Range")
    accept_ranges = upstream.headers.get("Accept-Ranges", "bytes")
    etag = upstream.headers.get("ETag")
    last_mod = upstream.headers.get("Last-Modified")

    if not content_length and not content_range:
        try:
            h = requests.head(media_url, headers=HEADERS, timeout=15, allow_redirects=True)
            if h.headers.get("Content-Length"):
                content_length = h.headers["Content-Length"]
        except Exception:
            pass

    headers = {
        "Content-Type": content_type,
        "Accept-Ranges": accept_ranges,
        "Cache-Control": "no-store",
    }
    if content_length:
        headers["Content-Length"] = content_length
    if content_range:
        headers["Content-Range"] = content_range
    if etag:
        headers["ETag"] = etag
    if last_mod:
        headers["Last-Modified"] = last_mod
    if as_attachment:
        headers["Content-Disposition"] = f'attachment; filename="{filename}"'

    def generate():
        try:
            for chunk in upstream.iter_content(chunk_size=131072):
                if chunk:
                    yield chunk
        finally:
            try:
                upstream.close()
            except Exception:
                pass

    return Response(generate(), status=status, headers=headers)


@app.route("/api/download", methods=["GET", "HEAD", "OPTIONS"])
def api_download():
    if request.method == "OPTIONS":
        return "", 204

    media_url = request.args.get("url", "").strip()
    filename = request.args.get("filename", "").strip()

    if not media_url or not is_safe_remote_url(media_url):
        return "Invalid media URL", 400

    if not filename:
        path = urlparse(media_url).path
        base = os.path.basename(path) or "quibbles_media"
        if "." not in base:
            ext = ".mp4" if classify_media(media_url) in ("video", "hls") else ".jpg"
            base += ext
        filename = base

    filename = re.sub(r'[^a-zA-Z0-9._-]', '_', filename)

    if request.method == "HEAD":
        try:
            r = requests.head(media_url, headers=HEADERS, timeout=20, allow_redirects=True)
            r.raise_for_status()
            headers = {
                "Accept-Ranges": r.headers.get("Accept-Ranges", "bytes"),
                "Cache-Control": "no-store",
                "Content-Disposition": f'attachment; filename="{filename}"',
            }
            if r.headers.get("Content-Length"):
                headers["Content-Length"] = r.headers["Content-Length"]
            if r.headers.get("Content-Type"):
                headers["Content-Type"] = r.headers["Content-Type"]
            if r.headers.get("ETag"):
                headers["ETag"] = r.headers["ETag"]
            return ("", 200, headers)
        except Exception:
            return ("", 200, {"Accept-Ranges": "bytes"})

    try:
        return stream_upstream(media_url, as_attachment=True, filename=filename)
    except Exception as e:
        return f"Download failed: {e}", 502


@app.route("/api/proxy", methods=["GET", "HEAD", "OPTIONS"])
def api_proxy():
    if request.method == "OPTIONS":
        return "", 204

    media_url = request.args.get("url", "").strip()
    if not media_url or not is_safe_remote_url(media_url):
        return "Invalid media URL", 400

    try:
        return stream_upstream(media_url, as_attachment=False, filename="")
    except Exception as e:
        return f"Proxy failed: {e}", 502


@app.route("/api/ytdlp")
def api_ytdlp():
    post_url = request.args.get("url", "").strip()
    if not validate_post_url(post_url):
        return "Invalid Quibbles post URL", 400
    if not yt_dlp:
        return "yt-dlp is not installed", 500

    tmpdir = tempfile.mkdtemp(prefix="quibbles_")
    try:
        outtmpl = os.path.join(tmpdir, "media.%(ext)s")
        opts = {
            "outtmpl": outtmpl,
            "format": "best[ext=mp4]/bestvideo[ext=mp4]+bestaudio[ext=m4a]/best",
            "merge_output_format": "mp4",
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "http_headers": HEADERS,
            "socket_timeout": 30,
        }
        if FFMPEG_PATH:
            opts["ffmpeg_location"] = FFMPEG_PATH

        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([post_url])

        files = [
            os.path.join(tmpdir, f)
            for f in os.listdir(tmpdir)
            if not f.endswith((".part", ".ytdl"))
        ]
        if not files:
            return "No downloadable media found by yt-dlp.", 404

        target = max(files, key=os.path.getsize)
        ext = os.path.splitext(target)[1] or ".mp4"

        @after_this_request
        def cleanup(response):
            try:
                shutil.rmtree(tmpdir, ignore_errors=True)
            except Exception:
                pass
            return response

        return send_file(target, as_attachment=True, download_name=f"quibbles_media{ext}")
    except Exception as e:
        shutil.rmtree(tmpdir, ignore_errors=True)
        return f"yt-dlp failed: {e}", 502


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    app.run(host="0.0.0.0", port=port, debug=False)
