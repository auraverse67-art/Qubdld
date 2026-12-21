import os
import re
import json
import tempfile
import shutil
import socket
import ipaddress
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

@app.after_request
def add_cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type"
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
    return any(k in low for k in ("avatar", "/icons/", "emoji", "favicon", "logo", "poster-"))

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

def extract_media_with_playwright(post_url: str):
    if not PLAYWRIGHT_AVAILABLE:
        return []
    captured = []

    def handle_response(response):
        try:
            url = response.url
            ctype = (response.headers.get("content-type") or "").lower()
            low = url.split("?")[0].lower()
            if (
                ctype.startswith("video/")
                or ctype.startswith("application/vnd.apple.mpegurl")
                or low.endswith((".mp4", ".m4v", ".webm", ".mov", ".m3u8"))
            ):
                captured.append(url)
        except Exception:
            pass

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage", "--single-process"]
            )
            page = browser.new_page(
                user_agent=HEADERS["User-Agent"],
                extra_http_headers={"Referer": "https://quibblesapp.com/"}
            )
            page.on("response", handle_response)
            page.goto(post_url, wait_until="networkidle", timeout=30000)
            page.wait_for_timeout(2000)
            browser.close()
    except Exception:
        pass

    results = []
    seen = set()
    for u in captured:
        if u in seen:
            continue
        seen.add(u)
        results.append({
            "url": u,
            "type": classify_media(u),
            "avatar_like": False,
        })
    return results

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

    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()

    if not validate_post_url(url):
        return jsonify({
            "ok": False,
            "error": "Please enter a valid public link like https://quibblesapp.com/post/..."
        }), 400

    try:
        r = requests.get(url, headers=HEADERS, timeout=20)
        r.raise_for_status()
        html = r.text
    except Exception as e:
        return jsonify({"ok": False, "error": f"Could not load page: {e}"}), 502

    media = extract_media_from_html(html, url)
    meta = extract_meta_info(html)

    has_video = any(m["type"] in ("video", "hls") for m in media)

    if not has_video and PLAYWRIGHT_AVAILABLE:
        pw_media = extract_media_with_playwright(url)
        seen = {m["url"] for m in media}
        for m in pw_media:
            if m["url"] not in seen:
                seen.add(m["url"])
                media.append(m)
        has_video = any(m["type"] in ("video", "hls") for m in media)

    if not has_video:
        ytdlp_urls = try_ytdlp_info(url)
        seen = {m["url"] for m in media}
        for u in ytdlp_urls:
            if u not in seen:
                seen.add(u)
                media.append({
                    "url": u,
                    "type": classify_media(u),
                    "avatar_like": False,
                })

    order = {"video": 0, "hls": 0, "image": 1, "file": 2}
    media.sort(key=lambda m: order.get(m["type"], 3))
    has_hls = any(m["type"] == "hls" for m in media)

    return jsonify({
        "ok": True,
        "post_url": url,
        "title": meta.get("title", ""),
        "description": meta.get("description", ""),
        "media": media,
        "has_hls": has_hls,
        "ffmpeg_available": bool(FFMPEG_PATH),
        "playwright_available": PLAYWRIGHT_AVAILABLE,
    })

@app.route("/api/download")
def api_download():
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

    try:
        upstream = requests.get(
            media_url, headers=HEADERS, stream=True, timeout=30, allow_redirects=True
        )
        upstream.raise_for_status()

        def generate():
            for chunk in upstream.iter_content(chunk_size=65536):
                if chunk:
                    yield chunk

        return Response(
            generate(),
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Content-Type": upstream.headers.get("Content-Type", "application/octet-stream"),
            }
        )
    except Exception as e:
        return f"Download failed: {e}", 502

@app.route("/api/proxy")
def api_proxy():
    media_url = request.args.get("url", "").strip()
    if not media_url or not is_safe_remote_url(media_url):
        return "Invalid media URL", 400

    try:
        upstream = requests.get(media_url, headers=HEADERS, stream=True, timeout=30)
        upstream.raise_for_status()

        def generate():
            for chunk in upstream.iter_content(chunk_size=65536):
                if chunk:
                    yield chunk

        return Response(
            generate(),
            headers={
                "Content-Type": upstream.headers.get("Content-Type", "application/octet-stream"),
                "Cache-Control": "no-store",
            }
        )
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
