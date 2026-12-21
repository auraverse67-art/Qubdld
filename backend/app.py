import os
import re
import json
import tempfile
import shutil
import socket
import ipaddress
from urllib.parse import urlparse, urljoin, quote
from flask import (
    Flask, request, jsonify, Response,
    render_template_string, send_file, after_this_request
)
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
    return any(k in low for k in ("avatar", "/icons/", "emoji", "favicon", "logo"))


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

    # 1. Meta tags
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

    # 2. <video> / <source>
    for video in soup.find_all("video"):
        if video.get("src"):
            found.append(video["src"])
        if video.get("poster"):
            found.append(video["poster"])
        for source in video.find_all("source"):
            if source.get("src"):
                found.append(source["src"])

    # 3. JSON-LD / embedded JSON scripts
    for script in soup.find_all("script"):
        stype = (script.get("type") or "").lower()
        sid = (script.get("id") or "").lower()
        text = script.string or script.get_text() or ""
        if not text.strip():
            continue
        if "json" in stype or "next_data" in sid or "initial" in sid:
            try:
                data = json.loads(text)
                walk_json_for_media(data, found)
            except Exception:
                pass

    # 4. Regex fallback on unescaped HTML
    unescaped = html.replace("\\/", "/").replace("\\u0026", "&")
    found.extend(MEDIA_EXT_REGEX.findall(unescaped))

    # 5. Normalize and dedupe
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

    # Prefer non-avatar media; if all are avatar-like, keep them
    non_avatar = [m for m in cleaned if not m["avatar_like"]]
    if non_avatar:
        cleaned = non_avatar

    # Sort: video/hls first, then image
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

@app.route("/healthz")
def healthz():
    return "ok", 200


@app.route("/api/extract", methods=["POST"])
def api_extract():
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

    # If nothing found, try yt-dlp generic extractor
    ytdlp_urls = []
    if not media:
        ytdlp_urls = try_ytdlp_info(url)
        seen = set()
        for u in ytdlp_urls:
            if u not in seen:
                seen.add(u)
                media.append({
                    "url": u,
                    "type": classify_media(u),
                    "avatar_like": False,
                })

    # Also indicate if HLS present so user can use server-side yt-dlp
    has_hls = any(m["type"] == "hls" for m in media)

    return jsonify({
        "ok": True,
        "post_url": url,
        "title": meta.get("title", ""),
        "description": meta.get("description", ""),
        "media": media,
        "has_hls": has_hls,
        "ffmpeg_available": bool(FFMPEG_PATH),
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
            media_url,
            headers=HEADERS,
            stream=True,
            timeout=30,
            allow_redirects=True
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

        return send_file(
            target,
            as_attachment=True,
            download_name=f"quibbles_media{ext}"
        )
    except Exception as e:
        shutil.rmtree(tmpdir, ignore_errors=True)
        return f"yt-dlp failed: {e}", 502


HTML_PAGE = r"""
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Quibbles Media Saver</title>
<style>
  :root { --green: #10b981; --bg: #0f172a; --card: #1e293b; --text: #f1f5f9; --muted: #94a3b8; }
  * { box-sizing: border-box; }
  body {
    margin: 0; padding: 16px;
    font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
    background: var(--bg); color: var(--text);
  }
  .wrap { max-width: 560px; margin: 0 auto; }
  h1 { font-size: 22px; margin: 0 0 4px; }
  .sub { color: var(--muted); font-size: 13px; margin-bottom: 16px; }
  .card {
    background: var(--card);
    border-radius: 14px;
    padding: 14px;
    margin-bottom: 14px;
    border: 1px solid #334155;
  }
  input[type="url"] {
    width: 100%;
    padding: 12px;
    border-radius: 10px;
    border: 1px solid #475569;
    background: #0f172a;
    color: var(--text);
    font-size: 15px;
    outline: none;
  }
  .row { display: flex; gap: 8px; margin-top: 10px; flex-wrap: wrap; }
  button, a.btn {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    padding: 11px 14px;
    border-radius: 10px;
    border: none;
    font-weight: 600;
    font-size: 14px;
    cursor: pointer;
    text-decoration: none;
  }
  .primary { background: var(--green); color: #052e16; flex: 1; }
  .secondary { background: #334155; color: var(--text); }
  button:disabled { opacity: 0.6; cursor: not-allowed; }
  .msg { font-size: 13px; margin-top: 10px; color: var(--muted); word-break: break-word; }
  .media-item {
    background: #0f172a;
    border: 1px solid #334155;
    border-radius: 12px;
    padding: 10px;
    margin-top: 10px;
  }
  .badge {
    display: inline-block;
    font-size: 11px;
    padding: 3px 8px;
    border-radius: 999px;
    background: #064e3b;
    color: #6ee7b7;
    margin-bottom: 6px;
    text-transform: uppercase;
  }
  .badge.hls { background: #4c1d95; color: #ddd6fe; }
  .badge.image { background: #1e3a8a; color: #bfdbfe; }
  .url-box {
    font-size: 11px;
    color: var(--muted);
    word-break: break-all;
    margin-bottom: 8px;
  }
  video, img.preview {
    width: 100%;
    max-height: 320px;
    border-radius: 10px;
    background: #000;
    margin-bottom: 8px;
  }
  .hidden { display: none; }
  details { font-size: 12px; color: var(--muted); margin-top: 10px; }
  pre {
    white-space: pre-wrap;
    word-break: break-all;
    background: #020617;
    padding: 10px;
    border-radius: 8px;
    max-height: 220px;
    overflow: auto;
  }
</style>
</head>
<body>
<div class="wrap">
  <h1>Quibbles Media Saver</h1>
  <div class="sub">Paste a public Quibbles post link and download its photo/video.</div>

  <div class="card">
    <input id="postUrl" type="url" placeholder="https://quibblesapp.com/post/..." />
    <div class="row">
      <button class="secondary" onclick="pasteLink()">Paste</button>
      <button id="fetchBtn" class="primary" onclick="fetchMedia()">Fetch Media</button>
    </div>
    <div id="status" class="msg"></div>
  </div>

  <div id="resultCard" class="card hidden">
    <div id="postTitle" style="font-weight:600; margin-bottom:6px;"></div>
    <div id="postDesc" class="msg" style="margin-top:0;"></div>
    <div id="mediaList"></div>
    <div id="hlsBox" class="row hidden">
      <a id="ytdlpBtn" class="btn primary" href="#">Download via Server (HLS/Merge)</a>
    </div>
    <details>
      <summary>Show debug info</summary>
      <pre id="debugBox"></pre>
    </details>
  </div>
</div>

<script>
async function pasteLink() {
  try {
    const text = await navigator.clipboard.readText();
    document.getElementById("postUrl").value = text.trim();
  } catch (e) {
    alert("Clipboard permission denied. Please paste manually.");
  }
}

function esc(s) {
  return String(s || "").replace(/[&<>"']/g, m => ({
    "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"
  }[m]));
}

async function fetchMedia() {
  const url = document.getElementById("postUrl").value.trim();
  const status = document.getElementById("status");
  const resultCard = document.getElementById("resultCard");
  const mediaList = document.getElementById("mediaList");
  const debugBox = document.getElementById("debugBox");
  const hlsBox = document.getElementById("hlsBox");
  const fetchBtn = document.getElementById("fetchBtn");

  if (!url) {
    status.textContent = "Please paste a Quibbles post link first.";
    return;
  }

  fetchBtn.disabled = true;
  status.textContent = "Fetching media...";
  resultCard.classList.add("hidden");
  mediaList.innerHTML = "";
  hlsBox.classList.add("hidden");

  try {
    const res = await fetch("/api/extract", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({url})
    });
    const data = await res.json();
    debugBox.textContent = JSON.stringify(data, null, 2);

    if (!data.ok) {
      status.textContent = data.error || "Failed to fetch.";
      resultCard.classList.remove("hidden");
      return;
    }

    status.textContent = data.media.length
      ? `Found ${data.media.length} media item(s).`
      : "No media links found. Open debug info below.";

    document.getElementById("postTitle").textContent = data.title || "Quibbles Post";
    document.getElementById("postDesc").textContent = data.description || "";
    resultCard.classList.remove("hidden");

    const pageUrlEnc = encodeURIComponent(data.post_url);
    document.getElementById("ytdlpBtn").href = `/api/ytdlp?url=${pageUrlEnc}`;

    if (data.has_hls) {
      hlsBox.classList.remove("hidden");
    }

    data.media.forEach((m, idx) => {
      const div = document.createElement("div");
      div.className = "media-item";

      const badgeClass = m.type === "image" ? "badge image" : (m.type === "hls" ? "badge hls" : "badge");
      const label = m.type === "video" ? "VIDEO" : (m.type === "hls" ? "HLS STREAM" : (m.type === "image" ? "IMAGE" : "FILE"));

      let previewHtml = "";
      const proxyUrl = `/api/proxy?url=${encodeURIComponent(m.url)}`;
      if (m.type === "image") {
        previewHtml = `<img class="preview" src="${proxyUrl}" alt="preview" />`;
      } else if (m.type === "video") {
        previewHtml = `<video controls playsinline src="${proxyUrl}"></video>`;
      }

      const filename = `quibbles_${Date.now()}_${idx + 1}${m.type === "image" ? ".jpg" : ".mp4"}`;
      const dlUrl = `/api/download?url=${encodeURIComponent(m.url)}&filename=${encodeURIComponent(filename)}`;

      div.innerHTML = `
        <div class="${badgeClass}">${label}</div>
        ${previewHtml}
        <div class="url-box">${esc(m.url)}</div>
        <div class="row">
          <a class="btn primary" href="${dlUrl}">Download ${idx + 1}</a>
          <a class="btn secondary" href="${esc(m.url)}" target="_blank" rel="noopener">Open Source</a>
        </div>
      `;
      mediaList.appendChild(div);
    });
  } catch (e) {
    status.textContent = "Error: " + e.message;
  } finally {
    fetchBtn.disabled = false;
  }
}
</script>
</body>
</html>
"""


@app.route("/")
def index():
    return render_template_string(HTML_PAGE)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port, debug=False)
