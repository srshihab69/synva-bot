import asyncio
import hashlib
import html
import json
import logging
import os
import re
import secrets
import shutil
import struct
import subprocess
import time
import uuid
from urllib.parse import quote, urljoin, urlparse

import aiohttp
from aiohttp import web
import yt_dlp

from core import config
from core.telegram_api import (
    answer_callback_query,
    delete_message,
    edit_message_text,
    format_duration,
    get_session,
    keep_chat_action,
    reply_params,
    send_chat_action,
    send_message,
    tg_api,
    tg_file_url,
)
from security.sanitizer import is_safe_public_url, redact_secret, sanitize_filename

logger = logging.getLogger("synva")

SOCIAL_MEDIA_DOMAINS = (
    "instagram.com",
    "instagr.am",
    "facebook.com",
    "fb.watch",
    "fb.com",
    "x.com",
    "twitter.com",
    "youtube.com",
    "youtu.be",
    "pinterest.com",
    "pin.it",
    "reddit.com",
    "v.redd.it",
)

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_synva_route_cache = {"base": "", "method": "", "url": ""}


def _get_synva_api_url() -> str:
    for key in ("SYNVA_API", "synva_api"):
        val = getattr(config, key, "") or os.getenv(key, "")
        if val and str(val).strip():
            return str(val).strip().rstrip("/")
    return ""


def _get_synva_access_key() -> str:
    for key in ("ACCESS_SYNVA_API", "access_synva_api"):
        val = getattr(config, key, "") or os.getenv(key, "")
        if val and str(val).strip():
            return str(val).strip()
    return ""


def _redact_all(text: object) -> str:
    txt = redact_secret(str(text or ""))
    access_key = _get_synva_access_key()
    if access_key:
        txt = txt.replace(access_key, "[REDACTED]")
    return txt


def _clean_err(err: object, limit: int = 180) -> str:
    txt = ANSI_RE.sub("", str(err or "Unknown error"))
    txt = re.sub(r";\s*please report this issue on https?://\S+.*$", "", txt, flags=re.I)
    txt = _redact_all(txt)
    txt = re.sub(r"\s+", " ", txt).strip()
    if len(txt) > limit:
        txt = txt[: limit - 3] + "..."
    return txt


def _get_ffmpeg_path() -> str:
    sys_ff = shutil.which("ffmpeg")
    if sys_ff:
        return sys_ff
    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and os.path.exists(exe):
            return exe
    except Exception:
        pass
    return ""


def _has_ffmpeg() -> bool:
    return bool(_get_ffmpeg_path())


def _probe_mp4_duration(data: bytes) -> str:
    if not data or len(data) < 40:
        return "N/A"
    chunks = [data[:262144]]
    if len(data) > 262144:
        chunks.append(data[-262144:])
    for chunk in chunks:
        start = 0
        while True:
            idx = chunk.find(b"mvhd", start)
            if idx == -1 or idx + 36 > len(chunk):
                break
            if idx >= 4:
                try:
                    box_size = struct.unpack(">I", chunk[idx - 4 : idx])[0]
                    if box_size not in (108, 120):
                        start = idx + 4
                        continue
                except Exception:
                    pass
            ver = chunk[idx + 4]
            try:
                if ver == 0 and idx + 24 <= len(chunk):
                    timescale, dur = struct.unpack(">II", chunk[idx + 16 : idx + 24])
                elif ver == 1 and idx + 36 <= len(chunk):
                    timescale, dur = struct.unpack(">IQ", chunk[idx + 24 : idx + 36])
                else:
                    start = idx + 4
                    continue
                if timescale > 0 and dur > 0:
                    secs = dur / timescale
                    if 0.5 <= secs <= 86400:
                        return format_duration(secs)
            except Exception:
                pass
            start = idx + 4
    return "N/A"


def _convert_bytes_to_mp3(video_bytes: bytes) -> tuple:
    ff = _get_ffmpeg_path()
    if not ff:
        return video_bytes, "mp4"
    uid = uuid.uuid4().hex[:10]
    in_path = f"/tmp/sv_in_{uid}.mp4"
    out_path = f"/tmp/sv_out_{uid}.mp3"
    try:
        with open(in_path, "wb") as f:
            f.write(video_bytes)
        subprocess.run(
            [ff, "-y", "-i", in_path, "-vn", "-ab", "192k", "-f", "mp3", out_path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=45,
            check=True,
        )
        if os.path.exists(out_path):
            with open(out_path, "rb") as f:
                return f.read(), "mp3"
    except Exception:
        pass
    finally:
        for p in (in_path, out_path):
            try:
                if os.path.exists(p):
                    os.remove(p)
            except Exception:
                pass
    return video_bytes, "mp4"


def is_supported_social_url(text: str) -> bool:
    low = text.lower()
    if "tiktok.com" in low or "vm.tiktok.com" in low or "vt.tiktok.com" in low:
        return True
    return any(domain in low for domain in SOCIAL_MEDIA_DOMAINS)


def _format_views(count) -> str:
    if not count:
        return "N/A"
    try:
        n = int(count)
    except Exception:
        return "N/A"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def _detect_platform(url: str) -> str:
    low = url.lower()
    if "tiktok.com" in low or "vm.tiktok.com" in low or "vt.tiktok.com" in low:
        return "tiktok"
    if "instagram.com" in low or "instagr.am" in low:
        return "instagram"
    if "facebook.com" in low or "fb.watch" in low or "fb.com" in low:
        return "facebook"
    if "youtube.com" in low or "youtu.be" in low:
        return "youtube"
    if "twitter.com" in low or "x.com" in low:
        return "twitter"
    if "reddit.com" in low or "v.redd.it" in low:
        return "reddit"
    if "pinterest.com" in low or "pin.it" in low:
        return "pinterest"
    return "generic"


def _ytdlp_search_sync(query: str, limit: int = 5) -> list:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "extract_flat": True,
        "format": "best",
        "socket_timeout": 8,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        data = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)
    entries = (data or {}).get("entries") or []
    results = []
    for entry in entries[:limit]:
        if not entry:
            continue
        vid_id = entry.get("id") or ""
        vid_url = entry.get("url") or (f"https://www.youtube.com/watch?v={vid_id}" if vid_id else "")
        if vid_url and not vid_url.startswith("http"):
            vid_url = f"https://www.youtube.com/watch?v={vid_url}"
        if not vid_url:
            continue
        results.append(
            {
                "title": (entry.get("title") or "YouTube Video").strip(),
                "channel": (entry.get("uploader") or entry.get("channel") or "YouTube").strip(),
                "duration": format_duration(entry.get("duration")),
                "views": _format_views(entry.get("view_count")),
                "url": vid_url,
            }
        )
    return results


async def search_youtube(query: str, limit: int = 5) -> list:
    session = get_session()
    if config.YT_API_KEY and session is not None:
        try:
            search_url = (
                f"https://www.googleapis.com/youtube/v3/search"
                f"?part=snippet&type=video&maxResults={limit}&q={quote(query)}&key={quote(config.YT_API_KEY)}"
            )
            async with session.get(search_url, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                if resp.status == 200:
                    sdata = await resp.json()
                    items = sdata.get("items") or []
                    vid_ids = [it["id"]["videoId"] for it in items if it.get("id", {}).get("videoId")]
                    stats_map = {}
                    if vid_ids:
                        details_url = (
                            f"https://www.googleapis.com/youtube/v3/videos"
                            f"?part=contentDetails,statistics&id={','.join(vid_ids)}&key={quote(config.YT_API_KEY)}"
                        )
                        async with session.get(details_url, timeout=aiohttp.ClientTimeout(total=8)) as dresp:
                            if dresp.status == 200:
                                ddata = await dresp.json()
                                for dit in ddata.get("items") or []:
                                    stats_map[dit["id"]] = dit
                    results = []
                    for it in items:
                        vid = it.get("id", {}).get("videoId")
                        if not vid:
                            continue
                        snip = it.get("snippet", {})
                        det = stats_map.get(vid, {})
                        iso_dur = det.get("contentDetails", {}).get("duration", "")
                        dur_str = "N/A"
                        m = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", iso_dur)
                        if m:
                            h = int(m.group(1) or 0)
                            mn = int(m.group(2) or 0)
                            sc = int(m.group(3) or 0)
                            dur_str = format_duration(h * 3600 + mn * 60 + sc)
                        views = _format_views(det.get("statistics", {}).get("viewCount"))
                        results.append(
                            {
                                "title": snip.get("title", "YouTube Video"),
                                "channel": snip.get("channelTitle", "YouTube"),
                                "duration": dur_str,
                                "views": views,
                                "url": f"https://www.youtube.com/watch?v={vid}",
                            }
                        )
                    if results:
                        return results
        except Exception as exc:
            logger.warning("YT Data API fallback: %s", _redact_all(exc))

    try:
        return await asyncio.to_thread(_ytdlp_search_sync, query, limit)
    except Exception as exc:
        logger.warning("YT search error: %s", _redact_all(exc))
        return []


def _synva_auth_headers(access_key: str, include_json: bool = False) -> dict:
    headers = {
        "Accept": "application/json, */*",
        "User-Agent": DEFAULT_UA,
    }
    if include_json:
        headers["Content-Type"] = "application/json"
    if access_key:
        headers["Authorization"] = f"Bearer {access_key}"
        headers["X-API-Key"] = access_key
        headers["X-Access-Key"] = access_key
        headers["X-Access-Token"] = access_key
        headers["X-Password"] = access_key
    return headers


def _same_origin(url_a: str, url_b: str) -> bool:
    try:
        pa = urlparse(url_a)
        pb = urlparse(url_b)
        return bool(pa.netloc) and pa.netloc.lower() == pb.netloc.lower()
    except Exception:
        return False


def _resolve_synva_media_url(raw_url: str, synva_base: str) -> str:
    cleaned = str(raw_url or "").strip()
    if not cleaned:
        return ""
    if cleaned.startswith(("http://", "https://")):
        return cleaned
    if cleaned.startswith("/"):
        return urljoin(synva_base + "/", cleaned.lstrip("/"))
    return urljoin(synva_base + "/", cleaned)


def _extract_synva_bundle(data: dict, synva_base: str, audio_only: bool) -> dict | None:
    if not isinstance(data, dict):
        return None
    inner = data.get("data") if isinstance(data.get("data"), dict) else (
        data.get("result") if isinstance(data.get("result"), dict) else data
    )

    title = (
        inner.get("title")
        or inner.get("videoTitle")
        or data.get("title")
        or (inner.get("filename") or "").rsplit(".", 1)[0]
        or ""
    )
    author = (
        inner.get("author")
        or inner.get("channelName")
        or inner.get("channel")
        or inner.get("uploader")
        or data.get("author")
        or ""
    )
    if isinstance(author, dict):
        author = author.get("nickname") or author.get("name") or author.get("unique_id") or ""

    raw_dur = inner.get("duration") or inner.get("lengthSeconds") or data.get("duration")
    dur_str = ""
    if raw_dur:
        dur_str = str(raw_dur) if (isinstance(raw_dur, str) and ":" in raw_dur) else format_duration(raw_dur)

    quality = inner.get("quality") or data.get("quality") or ("MP3 Audio" if audio_only else "HD Video")
    music = _resolve_synva_media_url(inner.get("music") or inner.get("audio") or data.get("music") or "", synva_base)

    items = []
    raw_items = (
        inner.get("items")
        or inner.get("picker")
        or inner.get("medias")
        or inner.get("images")
        or data.get("items")
        or []
    )
    if isinstance(raw_items, list):
        for entry in raw_items:
            if isinstance(entry, str):
                resolved = _resolve_synva_media_url(entry, synva_base)
                if resolved:
                    low = resolved.lower()
                    mtype = "photo" if any(ext in low for ext in (".jpg", ".jpeg", ".png", ".webp")) else ("audio" if audio_only else "video")
                    items.append({"type": mtype, "url": resolved})
            elif isinstance(entry, dict):
                u = _resolve_synva_media_url(
                    entry.get("url") or entry.get("download_url") or entry.get("downloadUrl") or "",
                    synva_base,
                )
                if u:
                    raw_t = str(entry.get("type") or "").lower()
                    if raw_t in ("photo", "image"):
                        mtype = "photo"
                    elif raw_t == "audio" or audio_only:
                        mtype = "audio"
                    else:
                        mtype = "video"
                    items.append({"type": mtype, "url": u})

    if not items:
        url_keys = (
            ("audio_url", "audioUrl", "music", "url", "download_url", "downloadUrl", "downloadedFileUrl", "media_url", "stream_url", "link", "file")
            if audio_only
            else ("hd_url", "hdplay", "url", "download_url", "downloadUrl", "downloadedFileUrl", "video_url", "videoUrl", "media_url", "stream_url", "play", "link", "file")
        )
        for k in url_keys:
            cand = inner.get(k) or data.get(k)
            if isinstance(cand, str) and cand.strip():
                resolved = _resolve_synva_media_url(cand, synva_base)
                if resolved:
                    items.append({"type": "audio" if audio_only else "video", "url": resolved})
                    break

    if not items:
        return None

    extra_qualities = []
    raw_formats = inner.get("formats") or data.get("formats") or []
    if isinstance(raw_formats, list):
        for f in raw_formats:
            if isinstance(f, dict) and f.get("url") and f.get("height"):
                resolved_f = _resolve_synva_media_url(f["url"], synva_base)
                if resolved_f:
                    extra_qualities.append((int(f["height"]), resolved_f))

    return {
        "title": str(title).strip(),
        "author": str(author).strip(),
        "duration": dur_str,
        "quality": str(quality).strip(),
        "music": music,
        "items": items,
        "extra_qualities": extra_qualities,
    }


async def test_tiktok_api() -> tuple:
    session = get_session()
    synva_url = _get_synva_api_url()
    access_key = _get_synva_access_key()
    if session is None:
        return False, "No Session"
    if not synva_url:
        return False, "SYNVA_API Missing"
    if not access_key:
        return False, "ACCESS_SYNVA_API Missing"
    try:
        parsed = urlparse(synva_url)
        health_url = f"{parsed.scheme}://{parsed.netloc}/"
        async with session.get(
            health_url,
            headers=_synva_auth_headers(access_key),
            timeout=aiohttp.ClientTimeout(total=8),
        ) as resp:
            if resp.status < 500:
                return True, f"SYNVA_API HTTP {resp.status}"
            return False, f"HTTP {resp.status}"
    except Exception as exc:
        return False, _clean_err(exc, 30)


async def _fetch_from_synva_api(
    session: aiohttp.ClientSession,
    target_url: str,
    audio_only: bool = False,
    progress_cb=None,
) -> tuple:
    synva_url = _get_synva_api_url()
    access_key = _get_synva_access_key()

    if not synva_url:
        return None, None, "SYNVA_API env variable is not configured"
    if not access_key:
        return None, None, "ACCESS_SYNVA_API env variable is not configured"

    parsed = urlparse(synva_url)
    synva_root = f"{parsed.scheme}://{parsed.netloc}".rstrip("/")
    has_custom_path = bool(parsed.path and parsed.path.strip("/"))

    candidates = []
    if _synva_route_cache["base"] == synva_url and _synva_route_cache["url"]:
        candidates.append((_synva_route_cache["method"], _synva_route_cache["url"]))

    if has_custom_path:
        default_routes = [
            ("POST", synva_url),
            ("GET", synva_url),
        ]
    else:
        default_routes = [
            ("POST", f"{synva_root}/api/download"),
            ("POST", f"{synva_root}/download"),
            ("POST", f"{synva_root}/"),
            ("GET", f"{synva_root}/download"),
            ("GET", f"{synva_root}/api/download"),
        ]
    for route in default_routes:
        if route not in candidates:
            candidates.append(route)

    payload = {
        "url": target_url,
        "audio_only": bool(audio_only),
        "mode": "audio" if audio_only else "video",
        "downloadMode": "audio" if audio_only else "auto",
        "format": "mp3" if audio_only else "mp4",
        "audioFormat": "mp3",
        "videoQuality": "720",
        "quality": "audio" if audio_only else "720p",
        "password": access_key,
        "access_key": access_key,
    }
    get_params = {
        "url": target_url,
        "audio_only": "true" if audio_only else "false",
        "mode": "audio" if audio_only else "video",
        "format": "mp3" if audio_only else "mp4",
    }

    errs = []
    for method, ep_url in candidates:
        try:
            if progress_cb is not None:
                await progress_cb("Requesting SYNVA_API engine...", 24)

            req_kwargs = {
                "headers": _synva_auth_headers(access_key, include_json=(method == "POST")),
                "timeout": aiohttp.ClientTimeout(total=90),
            }
            if method == "POST":
                req_kwargs["json"] = payload
            else:
                req_kwargs["params"] = get_params

            async with session.request(method, ep_url, **req_kwargs) as resp:
                if resp.status in (401, 403):
                    return None, None, f"SYNVA_API access denied (HTTP {resp.status}) - check ACCESS_SYNVA_API"

                if resp.status in (404, 405):
                    if _synva_route_cache["url"] == ep_url:
                        _synva_route_cache.update({"base": "", "method": "", "url": ""})
                    errs.append(f"{method} {urlparse(ep_url).path or '/'}: HTTP {resp.status}")
                    continue

                ctype = (resp.headers.get("Content-Type") or "").lower()

                if resp.status in (200, 206) and (
                    ctype.startswith("video/")
                    or ctype.startswith("audio/")
                    or "application/octet-stream" in ctype
                ):
                    _synva_route_cache.update({"base": synva_url, "method": method, "url": ep_url})
                    dl_limit = 150 * 1024 * 1024 if (_detect_platform(target_url) == "youtube" and audio_only) else config.MAX_UPLOAD_BYTES
                    content_length = int(resp.headers.get("Content-Length") or 0)
                    if content_length > dl_limit:
                        mb = content_length / (1024 * 1024)
                        return None, None, f"File size {mb:.1f} MB exceeds {config.MAX_UPLOAD_MB} MB limit"

                    chunks = []
                    received = 0
                    dl_start = time.time()
                    async for chunk in resp.content.iter_chunked(65536):
                        received += len(chunk)
                        if received > dl_limit:
                            mb = received / (1024 * 1024)
                            chunks.clear()
                            return None, None, f"File size {mb:.1f} MB exceeds {config.MAX_UPLOAD_MB} MB limit"
                        chunks.append(chunk)
                        if content_length > 0 and progress_cb is not None:
                            pct = 45.0 + (received / content_length) * 45.0
                            cur_mb = received / (1024 * 1024)
                            tot_mb = content_length / (1024 * 1024)
                            speed = cur_mb / max(time.time() - dl_start, 0.1)
                            await progress_cb(f"Downloading ({cur_mb:.1f} / {tot_mb:.1f} MB)...", pct, f"{speed:.1f} MB/s")

                    raw_bytes = b"".join(chunks)
                    if raw_bytes:
                        ext = "mp3" if ("mpeg" in ctype or audio_only) else "mp4"
                        return raw_bytes, {"ext": ext, "title": "", "author": "", "duration": ""}, ""
                    errs.append("SYNVA_API returned empty binary stream")
                    continue

                raw_body = await resp.text()
                try:
                    data = json.loads(raw_body)
                except Exception:
                    if resp.status >= 400:
                        errs.append(f"SYNVA_API HTTP {resp.status}")
                    else:
                        errs.append(f"SYNVA_API non-JSON response ({ctype or 'unknown'})")
                    continue

                if resp.status >= 400:
                    err_obj = data.get("error") if isinstance(data, dict) else None
                    err_msg = (
                        (err_obj.get("message") or err_obj.get("code") if isinstance(err_obj, dict) else err_obj)
                        or (data.get("detail") or data.get("message") if isinstance(data, dict) else "")
                        or f"HTTP {resp.status}"
                    )
                    return None, None, f"SYNVA_API: {_clean_err(err_msg, 140)}"

                bundle = _extract_synva_bundle(data, synva_root, audio_only=audio_only)
                if bundle:
                    _synva_route_cache.update({"base": synva_url, "method": method, "url": ep_url})
                    return None, bundle, ""

                err_obj = data.get("error") if isinstance(data, dict) else None
                err_msg = (
                    (err_obj.get("message") or err_obj.get("code") if isinstance(err_obj, dict) else err_obj)
                    or (data.get("detail") or data.get("message") if isinstance(data, dict) else "")
                    or "No downloadable media URL in SYNVA_API response"
                )
                return None, None, f"SYNVA_API: {_clean_err(err_msg, 140)}"
        except Exception as exc:
            errs.append(f"SYNVA_API error: {_clean_err(exc, 120)}")

    return None, None, " | ".join(errs) or "SYNVA_API failed"


def _format_diagnostic_error(
    platform: str,
    target_url: str,
    errors: list,
    title: str = "",
    author: str = "",
    duration: str = "",
) -> str:
    label_map = {
        "tiktok": "TikTok",
        "instagram": "Instagram",
        "facebook": "Facebook",
        "youtube": "YouTube",
        "twitter": "Twitter / X",
        "reddit": "Reddit",
        "pinterest": "Pinterest",
        "generic": "Media",
    }
    p_name = label_map.get(platform, "Media")
    ff_stat = "OK" if _has_ffmpeg() else "Missing"
    api_stat = "Loaded" if _get_synva_api_url() else "Missing"
    auth_stat = "Loaded" if _get_synva_access_key() else "Missing"
    env_line = f"<code>Engine: SYNVA_API ({api_stat}) • Auth: {auth_stat} • FFmpeg: {ff_stat}</code>"

    meta_block = ""
    if title or author or (duration and duration != "N/A"):
        m_lines = []
        if title:
            m_lines.append(f"├─ 📌 <b>Title:</b> <code>{html.escape(title[:80])}</code>")
        if author:
            m_lines.append(f"├─ 👤 <b>Creator:</b> <code>{html.escape(author[:50])}</code>")
        if duration and duration != "N/A":
            m_lines.append(f"└─ ⏱️ <b>Duration:</b> <a href=\"{html.escape(target_url, quote=True)}\">{html.escape(duration)}</a>")
        meta_block = "<blockquote>" + "\n".join(m_lines) + "</blockquote>\n"

    lines = []
    for idx, err in enumerate(errors[:6]):
        prefix = "└─" if idx == len(errors[:6]) - 1 else "├─"
        lines.append(f"{prefix} <code>{html.escape(_clean_err(err, 170))}</code>")
    if not lines:
        lines.append("└─ <code>No downloadable stream returned by SYNVA_API.</code>")

    hint = ""
    joined = " ".join(errors).lower()
    if "synva_api" in joined and "not configured" in joined:
        hint = "\n<blockquote>💡 <b>Reason:</b> Set <code>SYNVA_API</code> in environment variables.</blockquote>"
    elif "access_synva_api" in joined or "401" in joined or "403" in joined:
        hint = "\n<blockquote>💡 <b>Reason:</b> Verify <code>ACCESS_SYNVA_API</code> password/token in environment variables.</blockquote>"
    elif "exceeds" in joined or "limit" in joined:
        hint = f"\n<blockquote>💡 <b>Reason:</b> Video exceeds Telegram bot {config.MAX_UPLOAD_MB} MB upload limit.</blockquote>"
    elif "private" in joined or "unavailable" in joined or "404" in joined:
        hint = "\n<blockquote>💡 <b>Reason:</b> Post is private, deleted, or age-restricted.</blockquote>"

    return (
        f"<blockquote>❌ <b>{p_name} Download Failed</b></blockquote>\n"
        + meta_block
        + f"<blockquote>⚙️ <b>Env:</b> {env_line}\n"
        + f"🔍 <b>Engine Diagnostics:</b>\n"
        + "\n".join(lines)
        + "</blockquote>"
        + hint
    )


async def handle_video_download(chat_id: int, msg: dict, text: str, audio_only: bool = False):
    session = get_session()
    msg_id = msg["message_id"]
    status_msg_id = None
    spin_index = 0
    spinner_frames = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
    start_ts = time.time()
    last_edit_ts = 0.0

    def next_loader() -> str:
        nonlocal spin_index
        frame = spinner_frames[spin_index % len(spinner_frames)]
        spin_index += 1
        return frame

    def build_progress_bar(percent: float) -> str:
        safe = max(0, min(100, round(percent)))
        total_segments = 10
        filled = round((safe / 100) * total_segments)
        return "▓" * filled + "░" * (total_segments - filled)

    async def update_status(title: str, step_text: str, percent: float = None, speed_text: str = "", force: bool = False):
        nonlocal status_msg_id, last_edit_ts
        now = time.time()
        if status_msg_id is not None and not force and (now - last_edit_ts) < 1.2:
            return
        loader = next_loader()
        elapsed = f"{now - start_ts:.1f}s"
        status_line = f"<code>{loader}</code> <i>{html.escape(step_text)}</i>"
        speed_part = f" • <code>{html.escape(speed_text)}</code>" if speed_text else ""
        bar_line = (
            f"\n<code>[{build_progress_bar(percent)}]</code> <b>{round(percent)}%</b>{speed_part} • <code>{elapsed}</code>"
            if percent is not None
            else ""
        )
        icon = "🎵" if audio_only else "🎬"
        content = (
            f"<blockquote>{icon} <b>{html.escape(title)}</b></blockquote>\n"
            f"<blockquote>{status_line}{bar_line}</blockquote>"
        )
        if status_msg_id is None:
            res = await send_message(
                chat_id,
                content,
                parse_mode="HTML",
                reply_to_message_id=msg_id,
            )
            if res and res.get("ok"):
                status_msg_id = res["result"]["message_id"]
                last_edit_ts = now
        else:
            last_edit_ts = now
            await edit_message_text(chat_id, status_msg_id, content, parse_mode="HTML")

    chat_action_name = "upload_voice" if audio_only else "upload_video"
    stop_action = asyncio.Event()
    action_task = asyncio.create_task(keep_chat_action(chat_id, chat_action_name, stop_action))
    error_trace = []
    platform = "generic"
    target_url = text.strip()
    yt_meta = msg.get("_yt_meta") or {}
    video_title = yt_meta.get("title") or "Social Media Video"
    author_name = yt_meta.get("channel") or "Creator"
    duration_text = yt_meta.get("duration") or "N/A"

    try:
        url_matches = re.findall(r"https?://[^\s]+", text)
        target_url = next((u for u in url_matches if "tiktoklite" not in u), None) or (
            url_matches[0] if url_matches else text.strip()
        )
        if not await asyncio.to_thread(is_safe_public_url, target_url):
            await send_message(
                chat_id,
                "<blockquote>⚠️ <b>URL Blocked:</b> Invalid, private, or unsafe URL detected.</blockquote>",
                parse_mode="HTML",
                reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
                reply_to_message_id=msg_id,
            )
            return

        platform = _detect_platform(target_url)
        if platform == "tiktok" and "?" in target_url:
            target_url = target_url.split("?", 1)[0]

        await update_status(
            yt_meta.get("title", f"{config.BOT_NAME} • Turbo Media Engine")[:45],
            f"Connecting to SYNVA_API ({platform.title()})...",
            12,
            force=True,
        )
        await send_chat_action(chat_id, chat_action_name)

        synva_url = _get_synva_api_url()
        access_key = _get_synva_access_key()

        async def _synva_prog(step: str, pct: float, spd: str = ""):
            await update_status(video_title[:45], step, pct, speed_text=spd)

        direct_bytes, multi_bundle, api_err = await _fetch_from_synva_api(
            session,
            target_url,
            audio_only=audio_only,
            progress_cb=_synva_prog,
        )
        if api_err:
            error_trace.append(api_err)

        sender = msg.get("from", {})
        if sender.get("first_name"):
            buyer_display = f"{sender['first_name']}{' ' + sender['last_name'] if sender.get('last_name') else ''}"
        elif sender.get("username"):
            buyer_display = f"@{sender['username']}"
        else:
            buyer_display = "User"

        buyer_html = (
            f'<a href="https://t.me/{html.escape(sender["username"], quote=True)}">{html.escape(buyer_display)}</a>'
            if sender.get("username")
            else f"<code>{html.escape(buyer_display)}</code>"
        )

        if multi_bundle and len(multi_bundle.get("items", [])) > 1 and not audio_only:
            items = multi_bundle["items"][:10]
            album_title = multi_bundle.get("title") or video_title or "Media Album"
            album_author = multi_bundle.get("author") or author_name or "Creator"
            await update_status(
                album_title[:40],
                f"Fetching {len(items)} album items concurrently...",
                48,
                force=True,
            )

            sem = asyncio.Semaphore(5)

            async def fetch_item(idx: int, it: dict):
                async with sem:
                    try:
                        same_synva = _same_origin(it["url"], synva_url)
                        if not same_synva and not await asyncio.to_thread(is_safe_public_url, it["url"]):
                            return (idx, it["type"], None, "Blocked URL")
                        hdrs = _synva_auth_headers(access_key) if same_synva else {"User-Agent": DEFAULT_UA}
                        async with session.get(
                            it["url"],
                            headers=hdrs,
                            timeout=aiohttp.ClientTimeout(total=20),
                        ) as r:
                            if r.status in (200, 206):
                                b = await r.read()
                                if len(b) <= config.MAX_UPLOAD_BYTES:
                                    return (idx, it["type"], b, "")
                                return (idx, it["type"], None, f"Item > {config.MAX_UPLOAD_MB}MB")
                            return (idx, it["type"], None, f"HTTP {r.status}")
                    except Exception as exc:
                        return (idx, it["type"], None, _clean_err(exc, 60))

            downloaded = await asyncio.gather(*(fetch_item(i, it) for i, it in enumerate(items)))
            valid_downloaded = [d for d in downloaded if d[2]]

            if valid_downloaded:
                await update_status(
                    album_title[:40],
                    f"Uploading {len(valid_downloaded)} items to Telegram...",
                    88,
                    force=True,
                )

                album_caption = (
                    f"<blockquote>🖼️ <b>{html.escape(album_title[:150])}</b></blockquote>\n"
                    f"<blockquote>┌─ 👤 <b>Creator:</b> <code>{html.escape(album_author)}</code>\n"
                    f"├─ 📦 <b>Items:</b> <code>{len(valid_downloaded)}</code>\n"
                    f"└─ 📥 <b>By:</b> {buyer_html}</blockquote>"
                )

                form = aiohttp.FormData()
                form.add_field("chat_id", str(chat_id))
                form.add_field("reply_parameters", json.dumps(reply_params(msg_id)))

                media_entries = []
                for pos, (_, m_type, m_bytes, _) in enumerate(valid_downloaded):
                    ext = "mp4" if m_type == "video" else "jpg"
                    field_name = f"file_{pos}"
                    form.add_field(field_name, m_bytes, filename=f"item_{pos}.{ext}")
                    entry = {"type": m_type, "media": f"attach://{field_name}"}
                    if pos == 0:
                        entry["caption"] = album_caption
                        entry["parse_mode"] = "HTML"
                    media_entries.append(entry)

                form.add_field("media", json.dumps(media_entries))
                send_res = await tg_api("sendMediaGroup", form_data=form)

                if send_res and send_res.get("ok"):
                    if status_msg_id:
                        await delete_message(chat_id, status_msg_id)
                    buttons = [[{"text": "🔗 Original Link", "url": target_url, "style": "primary"}]]
                    if multi_bundle.get("music") and not _same_origin(multi_bundle["music"], synva_url):
                        buttons.append([{"text": "🎵 Download Audio", "url": multi_bundle["music"], "style": "success"}])
                    buttons.append([config.CLOSE_BUTTON])
                    await send_message(
                        chat_id,
                        f"<blockquote>✅ <b>Album Delivered ({len(valid_downloaded)} items)</b></blockquote>",
                        parse_mode="HTML",
                        reply_markup={"inline_keyboard": buttons},
                        reply_to_message_id=msg_id,
                    )
                    config.bot_stats["tiktok_downloads"] += 1
                    return
                error_trace.append(f"Telegram sendMediaGroup failed: {_clean_err((send_res or {}).get('description', 'API error'))}")
            else:
                item_errs = ", ".join(d[3] for d in downloaded if d[3])
                error_trace.append(f"Album fetch failed: {item_errs}")

        video_download_url = ""
        if multi_bundle:
            if multi_bundle.get("title"):
                video_title = multi_bundle["title"]
            if multi_bundle.get("author"):
                author_name = multi_bundle["author"]
            if multi_bundle.get("duration"):
                duration_text = multi_bundle["duration"]
        quality_label = "MP3 Audio" if audio_only else ((multi_bundle.get("quality") or "HD Video") if multi_bundle else "HD Video")
        music_url = multi_bundle.get("music", "") if multi_bundle else ""
        extra_qualities = multi_bundle.get("extra_qualities", []) if multi_bundle else []

        if multi_bundle and multi_bundle.get("items"):
            video_download_url = multi_bundle["items"][0].get("url", "")

        media_bytes = direct_bytes
        media_ext = (multi_bundle.get("ext") if (direct_bytes and isinstance(multi_bundle, dict)) else None) or ("mp3" if audio_only else "mp4")
        oversized = False
        known_mb = None

        if media_bytes is None and video_download_url:
            same_synva = _same_origin(video_download_url, synva_url)
            if not same_synva and not await asyncio.to_thread(is_safe_public_url, video_download_url):
                error_trace.append("Returned media URL blocked by safety check")
            else:
                await update_status(video_title[:45], "Downloading stream from SYNVA_API...", 65, force=True)
                await send_chat_action(chat_id, chat_action_name)
                dl_limit = 150 * 1024 * 1024 if (platform == "youtube" and audio_only) else config.MAX_UPLOAD_BYTES
                dl_headers = _synva_auth_headers(access_key) if same_synva else {"User-Agent": DEFAULT_UA}
                try:
                    dl_start = time.time()
                    chunks = []
                    received_bytes = 0
                    async with session.get(
                        video_download_url,
                        headers=dl_headers,
                        timeout=aiohttp.ClientTimeout(total=65),
                    ) as video_resp:
                        if video_resp.status in (200, 206):
                            ctype = (video_resp.headers.get("Content-Type") or "").lower()
                            if "mpegurl" in ctype or "text/html" in ctype:
                                error_trace.append(f"Stream rejected (Content-Type: {ctype})")
                            else:
                                if "mpeg" in ctype or "mp3" in ctype:
                                    media_ext = "mp3"
                                content_length = int(video_resp.headers.get("Content-Length") or 0)
                                if content_length > dl_limit:
                                    oversized = True
                                    known_mb = content_length / (1024 * 1024)
                                else:
                                    async for chunk in video_resp.content.iter_chunked(65536):
                                        received_bytes += len(chunk)
                                        if received_bytes > dl_limit:
                                            oversized = True
                                            known_mb = (content_length or received_bytes) / (1024 * 1024)
                                            chunks.clear()
                                            break
                                        chunks.append(chunk)
                                        if content_length > 0:
                                            dl_percent = 65.0 + (received_bytes / content_length) * 25.0
                                            cur_mb = received_bytes / (1024 * 1024)
                                            tot_mb = content_length / (1024 * 1024)
                                            dl_elapsed = max(time.time() - dl_start, 0.1)
                                            speed_mb = (received_bytes / (1024 * 1024)) / dl_elapsed
                                            await update_status(
                                                video_title[:45],
                                                f"Downloading ({cur_mb:.1f} / {tot_mb:.1f} MB)...",
                                                dl_percent,
                                                f"{speed_mb:.1f} MB/s",
                                            )
                                    if not oversized and chunks:
                                        media_bytes = b"".join(chunks)
                        else:
                            error_trace.append(f"Stream HTTP {video_resp.status}")
                except Exception as exc:
                    error_trace.append(f"Stream error: {_clean_err(exc, 100)}")
                    media_bytes = None

        if media_bytes and audio_only and media_ext != "mp3":
            await update_status(video_title[:45], "Converting to MP3 audio...", 90, force=True)
            if duration_text == "N/A":
                probed_dur = await asyncio.to_thread(_probe_mp4_duration, media_bytes)
                if probed_dur != "N/A":
                    duration_text = probed_dur
            media_bytes, media_ext = await asyncio.to_thread(_convert_bytes_to_mp3, media_bytes)
            if len(media_bytes) > config.MAX_UPLOAD_BYTES:
                known_mb = len(media_bytes) / (1024 * 1024)
                oversized = True
                media_bytes = None

        if media_bytes and duration_text == "N/A" and not audio_only:
            probed_dur = await asyncio.to_thread(_probe_mp4_duration, media_bytes)
            if probed_dur != "N/A":
                duration_text = probed_dur

        def build_caption(size_label: str) -> str:
            head_icon = "🎵" if audio_only else "🎬"
            dur_html = f'<a href="{html.escape(target_url, quote=True)}">{html.escape(duration_text)}</a>'
            return (
                f"<blockquote>{head_icon} <b>{html.escape(video_title[:160])}</b></blockquote>\n"
                f"<blockquote>┌─ 👤 <b>Creator:</b> <code>{html.escape(author_name)}</code>\n"
                f"├─ ⏱️ <b>Duration:</b> {dur_html}\n"
                f"├─ 🎞️ <b>Quality:</b> <code>{html.escape(quality_label)}</code>\n"
                f"├─ 📦 <b>Size:</b> <code>{size_label}</code>\n"
                f"└─ 📥 <b>By:</b> {buyer_html}</blockquote>"
            )

        if oversized and video_download_url and not _same_origin(video_download_url, synva_url):
            if status_msg_id:
                await delete_message(chat_id, status_msg_id)
            size_label = f"{known_mb:.1f} MB" if known_mb else f">{config.MAX_UPLOAD_MB} MB"
            buttons = [[{"text": f"📥 {quality_label} ({size_label})", "url": video_download_url, "style": "success"}]]
            seen_h = set()
            for h, u in sorted(extra_qualities, key=lambda x: x[0], reverse=True):
                if h not in seen_h and u != video_download_url and not _same_origin(u, synva_url) and len(buttons) < 4:
                    seen_h.add(h)
                    buttons.append([{"text": f"📥 Download {h}p", "url": u, "style": "primary"}])
            if music_url and not audio_only and not _same_origin(music_url, synva_url):
                buttons.append([{"text": "🎵 Download Audio", "url": music_url, "style": "primary"}])
            buttons.append([config.CLOSE_BUTTON])
            await send_message(
                chat_id,
                build_caption(size_label)
                + f"\n<blockquote>⚠️ <b>File exceeds {config.MAX_UPLOAD_MB} MB Telegram bot limit!</b> Use direct buttons:</blockquote>",
                parse_mode="HTML",
                reply_markup={"inline_keyboard": buttons},
                reply_to_message_id=msg_id,
            )
            config.bot_stats["tiktok_downloads"] += 1
            return

        if not media_bytes:
            if status_msg_id:
                await delete_message(chat_id, status_msg_id)
            if oversized and known_mb:
                error_trace.append(f"File size {known_mb:.1f} MB exceeds {config.MAX_UPLOAD_MB} MB Telegram limit")
            await send_message(
                chat_id,
                _format_diagnostic_error(
                    platform,
                    target_url,
                    error_trace,
                    title=video_title if video_title != "Social Media Video" else "",
                    author=author_name if author_name != "Creator" else "",
                    duration=duration_text,
                ),
                parse_mode="HTML",
                reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
                reply_to_message_id=msg_id,
            )
            return

        size_in_mb = len(media_bytes) / (1024 * 1024)
        await update_status(video_title[:45], "Uploading to Telegram...", 100, force=True)
        await send_chat_action(chat_id, chat_action_name)

        buttons = [[{"text": "🔗 Original Link", "url": target_url, "style": "primary"}]]
        if music_url and not audio_only and not _same_origin(music_url, synva_url):
            buttons.append([{"text": "🎵 Download Audio", "url": music_url, "style": "success"}])
        buttons.append([config.CLOSE_BUTTON])

        form = aiohttp.FormData()
        form.add_field("chat_id", str(chat_id))
        if audio_only:
            mime = "audio/mpeg" if media_ext == "mp3" else "audio/mp4"
            form.add_field("audio", media_bytes, filename=f"synva_audio.{media_ext}", content_type=mime)
            form.add_field("title", video_title[:64])
            form.add_field("performer", author_name[:64])
        else:
            form.add_field("video", media_bytes, filename=f"synva_video.{media_ext}", content_type="video/mp4")
            form.add_field("supports_streaming", "true")
        form.add_field("caption", build_caption(f"{size_in_mb:.2f} MB"))
        form.add_field("parse_mode", "HTML")
        form.add_field("reply_parameters", json.dumps(reply_params(msg_id)))
        form.add_field("reply_markup", json.dumps({"inline_keyboard": buttons}))

        tg_res = await tg_api("sendAudio" if audio_only else "sendVideo", form_data=form)
        if not tg_res or not tg_res.get("ok"):
            if status_msg_id:
                await delete_message(chat_id, status_msg_id)
            error_trace.append(f"Telegram upload failed: {_clean_err((tg_res or {}).get('description', 'API error'))}")
            await send_message(
                chat_id,
                _format_diagnostic_error(
                    platform,
                    target_url,
                    error_trace,
                    title=video_title if video_title != "Social Media Video" else "",
                    author=author_name if author_name != "Creator" else "",
                    duration=duration_text,
                ),
                parse_mode="HTML",
                reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
                reply_to_message_id=msg_id,
            )
            return

        config.bot_stats["tiktok_downloads"] += 1
        if status_msg_id:
            await delete_message(chat_id, status_msg_id)

    except Exception as exc:
        logger.warning("Media download error: %s", _redact_all(exc))
        if status_msg_id:
            await delete_message(chat_id, status_msg_id)
        error_trace.append(f"Unhandled exception: {_clean_err(exc)}")
        await send_message(
            chat_id,
            _format_diagnostic_error(
                platform,
                target_url,
                error_trace,
                title=video_title if video_title != "Social Media Video" else "",
                author=author_name if author_name != "Creator" else "",
                duration=duration_text,
            ),
            parse_mode="HTML",
            reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
            reply_to_message_id=msg_id,
        )
    finally:
        stop_action.set()
        await action_task


def build_yt_search_view(token_key: str, data_bundle: dict) -> tuple:
    query = data_bundle["query"]
    results = data_bundle["results"]
    lines = []
    kb_rows = []

    for idx, item in enumerate(results):
        num = idx + 1
        v_title = html.escape(item["title"][:50])
        v_chan = html.escape(item["channel"][:25])
        v_dur = html.escape(item["duration"])
        v_views = html.escape(item["views"])
        lines.append(
            f"<b>{num}.</b> {v_title}\n"
            f"   └ 📺 <code>{v_chan}</code> • ⏱️ <code>{v_dur}</code> • 👁️ <code>{v_views}</code>"
        )
        short_btn_title = f"{num}. " + item["title"][:24] + ("..." if len(item["title"]) > 24 else "")
        kb_rows.append([{"text": short_btn_title, "callback_data": f"yt_pick:{token_key}:{idx}", "style": "primary"}])

    kb_rows.append([config.CLOSE_BUTTON])
    text_content = (
        f"<blockquote>🎬 <b>YouTube Search Results</b></blockquote>\n"
        f"<blockquote>🔍 <b>Query:</b> <code>{html.escape(query[:45])}</code>\n"
        f"⏳ <i>Auto-expires in 5 minutes</i></blockquote>\n"
        f"<blockquote>" + "\n\n".join(lines) + "</blockquote>\n"
        f"<blockquote>👇 <b>Tap any video below to choose options</b></blockquote>"
    )
    return text_content, {"inline_keyboard": kb_rows}


async def _schedule_delete(chat_id: int, message_id: int, delay: int = 300):
    await asyncio.sleep(delay)
    try:
        await delete_message(chat_id, message_id)
    except Exception:
        pass


async def handle_yt_command(chat_id: int, msg_id: int, query: str):
    if not query:
        await send_message(
            chat_id,
            "<blockquote>🎬 <b>YouTube Search</b></blockquote>\n<blockquote>Send <code>/yt song or video name</code> to search YouTube!</blockquote>",
            parse_mode="HTML",
            reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
            reply_to_message_id=msg_id,
        )
        return

    await send_chat_action(chat_id, "typing")
    status_res = await send_message(
        chat_id,
        f"<blockquote>🔎 <b>Searching YouTube:</b> <code>{html.escape(query[:60])}</code></blockquote>",
        parse_mode="HTML",
        reply_to_message_id=msg_id,
    )
    s_id = status_res["result"]["message_id"] if (status_res and status_res.get("ok")) else None

    results = await search_youtube(query, limit=5)
    config.bot_stats["yt_searches"] += 1

    if not results:
        err_txt = "<blockquote>❌ <b>No YouTube results found.</b> Try another keyword!</blockquote>"
        if s_id:
            await edit_message_text(chat_id, s_id, err_txt, parse_mode="HTML", reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]})
        else:
            await send_message(chat_id, err_txt, parse_mode="HTML", reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]}, reply_to_message_id=msg_id)
        return

    token_key = secrets.token_hex(4)
    bundle = {"query": query, "results": results}
    config.yt_search_cache[token_key] = bundle

    text_content, search_kb = build_yt_search_view(token_key, bundle)

    if s_id:
        await edit_message_text(chat_id, s_id, text_content, parse_mode="HTML", reply_markup=search_kb)
        asyncio.create_task(_schedule_delete(chat_id, s_id, 300))
    else:
        sent_msg = await send_message(chat_id, text_content, parse_mode="HTML", reply_markup=search_kb, reply_to_message_id=msg_id)
        if sent_msg and sent_msg.get("ok"):
            asyncio.create_task(_schedule_delete(chat_id, sent_msg["result"]["message_id"], 300))


async def handle_yt_callback(cq: dict, chat_id: int, msg_id: int, user: dict, data: str) -> bool:
    if data.startswith("yt_pick:"):
        _, token_key, idx_str = data.split(":", 2)
        bundle = config.yt_search_cache.get(token_key)
        if not bundle or not bundle.get("results"):
            await answer_callback_query(cq["id"], "❌ Search expired. Run /yt again.", show_alert=True)
            return True
        idx = int(idx_str) if idx_str.isdigit() else -1
        results = bundle["results"]
        if idx < 0 or idx >= len(results):
            await answer_callback_query(cq["id"], "❌ Invalid video selected.", show_alert=True)
            return True

        await answer_callback_query(cq["id"], "", show_alert=False)
        picked = results[idx]
        detail_card = (
            f"<blockquote>🎬 <b>Selected YouTube Video</b></blockquote>\n"
            f"<blockquote>┌─ 📌 <b>Title:</b> {html.escape(picked['title'])}\n"
            f"├─ 📺 <b>Channel:</b> <code>{html.escape(picked['channel'])}</code>\n"
            f"├─ ⏱️ <b>Duration:</b> <code>{html.escape(picked['duration'])}</code>\n"
            f"├─ 👁️ <b>Views:</b> <code>{html.escape(picked['views'])}</code>\n"
            f"└─ 🔗 <b>URL:</b> <a href=\"{html.escape(picked['url'], quote=True)}\">Watch on YouTube</a></blockquote>\n"
            f"<blockquote>👇 <b>Select an action below:</b></blockquote>"
        )
        action_kb = {
            "inline_keyboard": [
                [{"text": "📥 Download Video", "callback_data": f"yt_act:dl:{token_key}:{idx}", "style": "primary"}],
                [{"text": "🎵 Download Audio", "callback_data": f"yt_act:mp3:{token_key}:{idx}", "style": "success"}],
                [
                    {"text": "🔙 Back", "callback_data": f"yt_back:{token_key}", "style": "primary"},
                    config.CLOSE_BUTTON,
                ],
            ]
        }
        new_msg = await send_message(
            chat_id,
            detail_card,
            parse_mode="HTML",
            reply_markup=action_kb,
            reply_to_message_id=msg_id,
        )
        if new_msg and new_msg.get("ok"):
            asyncio.create_task(_schedule_delete(chat_id, new_msg["result"]["message_id"], 300))
        return True

    if data.startswith("yt_back:"):
        _, token_key = data.split(":", 1)
        bundle = config.yt_search_cache.get(token_key)
        if not bundle or not bundle.get("results"):
            await answer_callback_query(cq["id"], "❌ Search expired.", show_alert=True)
            return True
        await answer_callback_query(cq["id"], "", show_alert=False)
        text_content, search_kb = build_yt_search_view(token_key, bundle)
        await edit_message_text(chat_id, msg_id, text_content, parse_mode="HTML", reply_markup=search_kb)
        return True

    if data.startswith("yt_act:"):
        _, mode, token_key, idx_str = data.split(":", 3)
        bundle = config.yt_search_cache.get(token_key)
        if not bundle or not bundle.get("results"):
            await answer_callback_query(cq["id"], "❌ Search expired. Run /yt again.", show_alert=True)
            return True
        idx = int(idx_str) if idx_str.isdigit() else -1
        results = bundle["results"]
        if idx < 0 or idx >= len(results):
            await answer_callback_query(cq["id"], "❌ Invalid video selected.", show_alert=True)
            return True
        picked = results[idx]
        await answer_callback_query(cq["id"], "⏳ Starting download...", show_alert=False)
        fake_msg = {"message_id": msg_id, "from": user, "_yt_meta": picked}
        await handle_video_download(chat_id, fake_msg, picked["url"], audio_only=(mode == "mp3"))
        return True

    return False


async def proxy_telegram_file(request: web.Request, filename: str, media_data: dict) -> web.StreamResponse:
    if not media_data or not media_data.get("fileId"):
        return web.Response(text="Link Expired or Not Found", status=404)

    session = get_session()
    if session is None or not config.BOT_TOKEN:
        return web.Response(text="Service Unavailable", status=503)

    file_path = media_data.get("filePath") or ""
    if not file_path:
        file_res = await tg_api("getFile", {"file_id": media_data["fileId"]})
        if file_res and file_res.get("ok"):
            file_path = file_res["result"].get("file_path") or ""
            media_data["filePath"] = file_path

    if not file_path:
        return web.Response(text="Media Not Available", status=404)

    req_headers = {}
    if request.headers.get("Range"):
        req_headers["Range"] = request.headers["Range"]

    async def open_tg_stream(path: str):
        return await session.get(tg_file_url(path), headers=req_headers)

    tg_resp = await open_tg_stream(file_path)
    if tg_resp.status == 404:
        await tg_resp.release()
        file_res = await tg_api("getFile", {"file_id": media_data["fileId"]})
        if file_res and file_res.get("ok"):
            file_path = file_res["result"].get("file_path") or ""
            media_data["filePath"] = file_path
            if file_path:
                tg_resp = await open_tg_stream(file_path)

    if tg_resp.status not in (200, 206):
        status = tg_resp.status
        await tg_resp.release()
        return web.Response(text="Media Stream Error", status=404 if status == 404 else 502)

    try:
        out_headers = {
            "Content-Type": tg_resp.headers.get("Content-Type", "application/octet-stream"),
            "Cache-Control": "private, max-age=300",
            "X-Content-Type-Options": "nosniff",
        }
        for header_name in ("Content-Length", "Content-Range", "Accept-Ranges"):
            if tg_resp.headers.get(header_name):
                out_headers[header_name] = tg_resp.headers[header_name]

        if request.query.get("download") == "1":
            ext = file_path.rsplit(".", 1)[-1] if "." in file_path else "bin"
            safe_name = sanitize_filename(f"{filename}.{ext}", "synva_file.bin")
            out_headers["Content-Disposition"] = f'attachment; filename="{safe_name}"'

        response = web.StreamResponse(status=tg_resp.status, headers=out_headers)
        await response.prepare(request)

        async for chunk in tg_resp.content.iter_chunked(65536):
            await response.write(chunk)

        await response.write_eof()
        return response
    finally:
        await tg_resp.release()
