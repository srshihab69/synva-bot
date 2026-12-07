import asyncio
import glob
import hashlib
import html
import json
import logging
import os
import re
import secrets
import shutil
import struct
import time
import uuid
from urllib.parse import quote, urlparse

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

INVIDIOUS_HOSTS = (
    "https://inv.nadeko.net",
    "https://invidious.nerdvpn.de",
    "https://yt.chocolatemoo53.com",
    "https://invidious.tiekoetter.com",
)

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class _YdlLogger:
    def __init__(self):
        self.warnings = []
        self.errors = []

    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        cleaned = _clean_err(msg, 160)
        if cleaned and cleaned not in self.warnings:
            self.warnings.append(cleaned)

    def error(self, msg):
        cleaned = _clean_err(msg, 160)
        if cleaned and cleaned not in self.errors:
            self.errors.append(cleaned)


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


def _detect_js_runtime() -> dict:
    sys_deno = shutil.which("deno")
    if sys_deno:
        return {"deno": {"path": sys_deno}}
    try:
        import deno
        deno_bin = deno.find_deno_bin()
        if deno_bin and os.path.exists(deno_bin):
            return {"deno": {"path": deno_bin}}
    except Exception:
        pass
    sys_node = shutil.which("node")
    if sys_node:
        return {"node": {"path": sys_node}}
    return {}


def _clean_err(err: object, limit: int = 180) -> str:
    txt = ANSI_RE.sub("", str(err or "Unknown error"))
    txt = re.sub(r";\s*please report this issue on https?://\S+.*$", "", txt, flags=re.I)
    txt = redact_secret(txt)
    txt = re.sub(r"\s+", " ", txt).strip()
    if len(txt) > limit:
        txt = txt[: limit - 3] + "..."
    return txt


def _decode_json_str(raw: str) -> str:
    if not raw:
        return ""
    try:
        return json.loads(f'"{raw}"')
    except Exception:
        return html.unescape(raw.replace("\\/", "/"))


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


def _write_cookie_cached(name: str, raw_cookies: str) -> str:
    if not raw_cookies or not raw_cookies.strip():
        return ""
    digest = hashlib.sha256(raw_cookies.encode("utf-8")).hexdigest()[:12]
    cookie_path = f"/tmp/synva_{name}_cookies_{digest}.txt"
    if os.path.exists(cookie_path):
        return cookie_path
    try:
        for old in glob.glob(f"/tmp/synva_{name}_cookies_*.txt"):
            try:
                os.remove(old)
            except Exception:
                pass
        with open(cookie_path, "w", encoding="utf-8") as f:
            f.write(raw_cookies)
        return cookie_path
    except Exception:
        return ""


def _get_cookie_file(platform: str = "youtube") -> str:
    if platform == "instagram":
        raw = getattr(config, "IG_COOKIES", "") or os.getenv("IG_COOKIES", "")
        return _write_cookie_cached("ig", raw)
    if platform == "facebook":
        raw = getattr(config, "FB_COOKIES", "") or os.getenv("FB_COOKIES", "")
        return _write_cookie_cached("fb", raw)
    raw = getattr(config, "YT_COOKIES", "") or os.getenv("YT_COOKIES", "")
    return _write_cookie_cached("yt", raw)


def _get_cobalt_instances() -> list:
    raw = getattr(config, "COBALT_API_URLS", None) or os.getenv("COBALT_API_URLS", "")
    if isinstance(raw, (list, tuple)):
        return [str(u).strip().rstrip("/") for u in raw if str(u).strip()]
    if isinstance(raw, str) and raw.strip():
        return [u.strip().rstrip("/") for u in raw.split(",") if u.strip()]
    return []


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


def _extract_youtube_id(url: str) -> str:
    m = re.search(r"(?:v=|\/|youtu\.be\/|embed\/|shorts\/)([0-9A-Za-z_-]{11})", url)
    return m.group(1) if m else ""


def _extract_instagram_shortcode(url: str) -> str:
    m = re.search(r"(?:instagram\.com|instagr\.am)/(?:reel|reels|p|tv)/([A-Za-z0-9_-]+)", url)
    return m.group(1) if m else ""


def _build_ydl_opts(
    fmt: str,
    flat: bool = False,
    outtmpl: str = None,
    url: str = "",
    ydl_logger: _YdlLogger = None,
    use_cookies: bool = True,
    yt_clients: list = None,
    size_guard: bool = False,
) -> dict:
    platform = _detect_platform(url) if url else "youtube"
    opts = {
        "quiet": True,
        "no_warnings": ydl_logger is None,
        "noplaylist": True,
        "skip_download": outtmpl is None,
        "format": fmt,
        "geo_bypass": True,
        "nocheckcertificate": True,
        "source_address": "0.0.0.0",
        "socket_timeout": 8,
        "retries": 1,
        "fragment_retries": 2,
        "concurrent_fragment_downloads": 6,
        "http_chunk_size": 1048576,
    }
    if ydl_logger is not None:
        opts["logger"] = ydl_logger
    ffmpeg_path = _get_ffmpeg_path()
    if ffmpeg_path:
        opts["ffmpeg_location"] = ffmpeg_path
        opts["merge_output_format"] = "mp4"
    js_rt = _detect_js_runtime()
    if js_rt:
        opts["js_runtimes"] = js_rt
        opts["remote_components"] = ["ejs:github"]
    if yt_clients:
        opts["extractor_args"] = {"youtube": {"player_client": yt_clients}}

    proxy_url = getattr(config, "YT_PROXY", "") or os.getenv("YT_PROXY", "")
    if proxy_url:
        opts["proxy"] = proxy_url

    if outtmpl is not None:
        opts["outtmpl"] = outtmpl
    if size_guard:
        def _size_hook(d):
            if d.get("status") == "downloading":
                tot = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                if tot > config.MAX_UPLOAD_BYTES:
                    raise yt_dlp.utils.DownloadError(f"FILE_TOO_LARGE:{tot}")

        opts["progress_hooks"] = [_size_hook]
    if flat:
        opts["extract_flat"] = True

    if use_cookies:
        cookie_file = _get_cookie_file(platform)
        if cookie_file and os.path.exists(cookie_file):
            opts["cookiefile"] = cookie_file
    return opts


def _extract_ytdlp_info(url: str, audio_only: bool = False) -> tuple:
    has_ff = _has_ffmpeg()
    if audio_only:
        fmt = "bestaudio[ext=m4a]/bestaudio/best"
    elif has_ff:
        fmt = (
            "best[ext=mp4][vcodec!=none][acodec!=none][filesize<45M]/"
            "bestvideo[ext=mp4][height<=720][filesize<38M]+bestaudio[ext=m4a][filesize<10M]/"
            "18/"
            "best[ext=mp4][vcodec!=none][acodec!=none]/"
            "bestvideo[height<=720]+bestaudio/"
            "bestvideo+bestaudio/"
            "best"
        )
    else:
        fmt = (
            "best[ext=mp4][vcodec!=none][acodec!=none][filesize<45M]/"
            "18/"
            "best[ext=mp4][vcodec!=none][acodec!=none]/"
            "best[vcodec!=none][acodec!=none]/"
            "best"
        )

    ydl_log = _YdlLogger()
    try:
        opts = _build_ydl_opts(fmt, url=url, ydl_logger=ydl_log, use_cookies=True)
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if info:
                return info, ""
    except Exception as exc:
        err = _clean_err(exc)
        if ydl_log.warnings:
            err = f"{err} | Warn: {ydl_log.warnings[-1]}"
        return None, err
    return None, "Empty metadata from yt-dlp"


def _download_ytdlp_file(url: str, audio_only: bool = False) -> tuple:
    uid = uuid.uuid4().hex[:10]
    outtmpl = f"/tmp/sv_{uid}.%(ext)s"
    has_ff = _has_ffmpeg()

    if audio_only:
        fmt = "bestaudio[ext=m4a][filesize<45M]/bestaudio[filesize<45M]/bestaudio[ext=m4a]/bestaudio/18/best"
    elif has_ff:
        fmt = (
            "best[ext=mp4][vcodec!=none][acodec!=none][filesize<45M]/"
            "bestvideo[ext=mp4][height<=720][filesize<38M]+bestaudio[ext=m4a][filesize<10M]/"
            "18/"
            "bestvideo[height<=720]+bestaudio/"
            "best[ext=mp4][vcodec!=none][acodec!=none]/"
            "bestvideo+bestaudio/"
            "best[vcodec!=none][acodec!=none]/"
            "best"
        )
    else:
        fmt = (
            "best[ext=mp4][vcodec!=none][acodec!=none][filesize<45M]/"
            "18/"
            "best[ext=mp4][vcodec!=none][acodec!=none]/"
            "best[vcodec!=none][acodec!=none]"
        )

    platform = _detect_platform(url)
    strategies = [(True, None)]
    if platform == "youtube":
        strategies.append((False, ["tv", "web_safari", "mweb"]))

    info = None
    last_err = ""
    try:
        for use_ck, clients in strategies:
            for leftover in glob.glob(f"/tmp/sv_{uid}.*"):
                try:
                    os.remove(leftover)
                except Exception:
                    pass
            ydl_log = _YdlLogger()
            try:
                opts = _build_ydl_opts(
                    fmt,
                    outtmpl=outtmpl,
                    url=url,
                    ydl_logger=ydl_log,
                    use_cookies=use_ck,
                    yt_clients=clients,
                    size_guard=True,
                )
                if audio_only and has_ff:
                    opts["postprocessors"] = [
                        {
                            "key": "FFmpegExtractAudio",
                            "preferredcodec": "mp3",
                            "preferredquality": "192",
                        }
                    ]
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=True)

                files = [f for f in glob.glob(f"/tmp/sv_{uid}.*") if not f.endswith((".part", ".ytdl"))]
                if not files:
                    last_err = "yt-dlp finished without output file"
                    continue

                filepath = max(files, key=os.path.getsize)
                fsize = os.path.getsize(filepath)
                if fsize > config.MAX_UPLOAD_BYTES:
                    os.remove(filepath)
                    mb = fsize / (1024 * 1024)
                    return None, info, "", f"File size {mb:.1f} MB exceeds {config.MAX_UPLOAD_MB} MB limit"

                ext = filepath.rsplit(".", 1)[-1].lower() if "." in filepath else ("mp3" if audio_only else "mp4")
                with open(filepath, "rb") as f:
                    data = f.read()
                return data, info, ext, ""
            except Exception as exc:
                raw_exc = str(exc)
                if "FILE_TOO_LARGE:" in raw_exc:
                    m = re.search(r"FILE_TOO_LARGE:(\d+)", raw_exc)
                    tot_b = int(m.group(1)) if m else config.MAX_UPLOAD_BYTES + 1
                    mb = tot_b / (1024 * 1024)
                    return None, info, "", f"File size {mb:.1f} MB exceeds {config.MAX_UPLOAD_MB} MB limit"
                err_msg = _clean_err(exc)
                if ydl_log.warnings:
                    err_msg = f"{err_msg} | Warn: {ydl_log.warnings[-1]}"
                last_err = err_msg

        if not has_ff and "requested format is not available" in last_err.lower():
            last_err += " (ffmpeg missing)"
        if platform == "youtube" and not _detect_js_runtime():
            last_err += " (deno/node JS runtime missing)"
        return None, info, "", last_err
    finally:
        for leftover in glob.glob(f"/tmp/sv_{uid}.*"):
            try:
                os.remove(leftover)
            except Exception:
                pass


def _ytdlp_search_sync(query: str, limit: int = 5) -> list:
    opts = _build_ydl_opts("best", flat=True, url="https://www.youtube.com")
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
            logger.warning("YT Data API fallback: %s", redact_secret(str(exc)))

    try:
        return await asyncio.to_thread(_ytdlp_search_sync, query, limit)
    except Exception as exc:
        logger.warning("YT search error: %s", redact_secret(str(exc)))
        return []


async def test_tiktok_api() -> tuple:
    session = get_session()
    if session is None:
        return False, "No Session"
    sample = "https://www.tiktok.com/@tiktok/video/7106594312292453675"
    try:
        async with session.get(
            f"https://www.tikwm.com/api/?url={quote(sample, safe='')}",
            headers={"User-Agent": DEFAULT_UA},
            timeout=aiohttp.ClientTimeout(total=8),
        ) as resp:
            if resp.status == 200:
                data = await resp.json(content_type=None)
                if isinstance(data, dict) and "code" in data:
                    return True, "API OK"
            return False, f"HTTP {resp.status}"
    except Exception as exc:
        return False, redact_secret(str(exc))[:30]


def _pick_direct_http_format(info: dict, audio_only: bool = False) -> tuple:
    formats = info.get("formats") or []
    if audio_only:
        audio_cands = [
            f for f in formats
            if f.get("url")
            and str(f.get("protocol", "")).startswith("http")
            and ".m3u8" not in str(f.get("url", "")).lower()
            and f.get("acodec") not in (None, "none")
            and f.get("vcodec") in (None, "none")
        ]
        if audio_cands:
            audio_cands.sort(key=lambda x: x.get("abr") or x.get("tbr") or 0, reverse=True)
            best_a = audio_cands[0]
            return best_a["url"], "Audio", best_a.get("http_headers") or {}
        return "", "", {}

    prog_cands = [
        f for f in formats
        if f.get("url")
        and str(f.get("protocol", "")).startswith("http")
        and ".m3u8" not in str(f.get("url", "")).lower()
        and f.get("vcodec") not in (None, "none")
        and f.get("acodec") not in (None, "none")
    ]
    if prog_cands:
        under_limit = [
            f for f in prog_cands
            if (f.get("filesize") or f.get("filesize_approx") or 0) <= config.MAX_UPLOAD_BYTES
        ]
        pool = under_limit if under_limit else prog_cands
        pool.sort(key=lambda x: (x.get("ext") == "mp4", x.get("height") or 0, x.get("tbr") or 0), reverse=True)
        best = pool[0]
        h = best.get("height")
        q_lbl = f"{h}p" if h else "HD Video"
        return best["url"], q_lbl, best.get("http_headers") or {}

    raw_url = info.get("url") or ""
    if (
        raw_url
        and ".m3u8" not in raw_url.lower()
        and info.get("vcodec") not in (None, "none")
        and info.get("acodec") not in (None, "none")
    ):
        h = info.get("height")
        return raw_url, (f"{h}p" if h else "HD Video"), info.get("http_headers") or {}

    return "", "", {}


async def _resolve_redirects(session: aiohttp.ClientSession, url: str) -> str:
    try:
        async with session.get(
            url,
            headers={"User-Agent": DEFAULT_UA},
            allow_redirects=True,
            timeout=aiohttp.ClientTimeout(total=8),
        ) as resp:
            final_u = str(resp.url)
            if final_u and await asyncio.to_thread(is_safe_public_url, final_u):
                return final_u
    except Exception:
        pass
    return url


async def _fetch_cobalt_api(session: aiohttp.ClientSession, url: str, audio_only: bool = False) -> tuple:
    instances = _get_cobalt_instances()
    if not instances:
        return None, "Cobalt API not configured"

    api_key = getattr(config, "COBALT_API_KEY", "") or os.getenv("COBALT_API_KEY", "")
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": DEFAULT_UA,
    }
    if api_key:
        headers["Authorization"] = f"Api-Key {api_key}"

    payload = {
        "url": url,
        "videoQuality": "720",
        "filenameStyle": "basic",
        "downloadMode": "audio" if audio_only else "auto",
        "audioFormat": "mp3",
    }

    errs = []
    for base in instances:
        try:
            async with session.post(
                f"{base}/",
                json=payload,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                data = await resp.json(content_type=None)
                if not isinstance(data, dict):
                    errs.append(f"{base}: Invalid JSON (HTTP {resp.status})")
                    continue
                status = data.get("status")
                if status in ("tunnel", "redirect") and data.get("url"):
                    return {
                        "title": (data.get("filename") or "Media").rsplit(".", 1)[0],
                        "author": "Creator",
                        "items": [{"type": "audio" if audio_only else "video", "url": data["url"]}],
                    }, ""
                if status == "picker" and data.get("picker"):
                    items = []
                    for p in data["picker"]:
                        if p.get("url"):
                            mtype = "photo" if p.get("type") == "photo" else "video"
                            items.append({"type": mtype, "url": p["url"]})
                    if items:
                        return {
                            "title": "Media Album",
                            "author": "Creator",
                            "items": items,
                            "music": data.get("audio") or "",
                        }, ""
                err_obj = data.get("error") or {}
                code = err_obj.get("code") or f"HTTP {resp.status}"
                errs.append(f"{base}: {code}")
        except Exception as exc:
            errs.append(f"{base}: {_clean_err(exc, 80)}")

    return None, "; ".join(errs) or "Cobalt failed"


async def _fetch_tiktok_api(session: aiohttp.ClientSession, url: str, audio_only: bool = False) -> tuple:
    errs = []
    headers = {"User-Agent": DEFAULT_UA}
    try:
        async with session.get(
            f"https://www.tikwm.com/api/?url={quote(url, safe='')}&hd=1",
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            if resp.status != 200:
                errs.append(f"TikWM HTTP {resp.status}")
            else:
                api_data = await resp.json(content_type=None)
                if isinstance(api_data, dict) and api_data.get("code") == 0 and api_data.get("data"):
                    data = api_data["data"]
                    author_info = data.get("author") or {}
                    author_name = author_info.get("nickname") or author_info.get("unique_id") or "TikTok Creator"
                    t_title = (data.get("title") or "TikTok Video").strip()
                    imgs = data.get("images") or []
                    if imgs and not audio_only:
                        return {
                            "title": t_title,
                            "author": author_name,
                            "items": [{"type": "photo", "url": u} for u in imgs],
                            "music": data.get("music") or "",
                            "duration": format_duration(data.get("duration")),
                        }, ""
                    v_u = (data.get("music") or "") if audio_only else (data.get("hdplay") or data.get("play") or "")
                    if v_u:
                        return {
                            "title": t_title,
                            "author": author_name,
                            "items": [{"type": "audio" if audio_only else "video", "url": v_u}],
                            "music": data.get("music") or "",
                            "duration": format_duration(data.get("duration")),
                        }, ""
                    errs.append("TikWM returned empty media URL")
                else:
                    msg = (api_data or {}).get("msg") if isinstance(api_data, dict) else "Invalid response"
                    errs.append(f"TikWM error: {_clean_err(msg, 100)}")
    except Exception as exc:
        errs.append(f"TikWM exception: {_clean_err(exc, 100)}")

    cobalt_res, cobalt_err = await _fetch_cobalt_api(session, url, audio_only=audio_only)
    if cobalt_res:
        return cobalt_res, ""
    if _get_cobalt_instances():
        errs.append(f"Cobalt: {cobalt_err}")

    return None, " | ".join(errs)


async def _fetch_instagram_direct_api(session: aiohttp.ClientSession, url: str, audio_only: bool = False) -> tuple:
    errs = []
    target = url
    if "/share/" in target.lower():
        target = await _resolve_redirects(session, target)

    shortcode = _extract_instagram_shortcode(target)
    if not shortcode:
        return None, "Invalid Instagram post/reel URL (shortcode not found)"

    embed_urls = (
        f"https://www.instagram.com/reel/{shortcode}/embed/captioned/",
        f"https://www.instagram.com/p/{shortcode}/embed/captioned/",
    )
    embed_headers = {
        "User-Agent": DEFAULT_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.instagram.com/",
    }
    for e_url in embed_urls:
        try:
            async with session.get(e_url, headers=embed_headers, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                if resp.status == 200:
                    body = await resp.text()
                    v_urls = re.findall(r'"video_url"\s*:\s*"([^"]+)"', body)
                    if not v_urls:
                        v_urls = re.findall(r'class="EmbeddedMediaImage"[^>]+src="([^"]+)"', body)
                    if not v_urls:
                        v_urls = re.findall(r'<video[^>]+src="([^"]+)"', body)

                    if v_urls:
                        clean_v = _decode_json_str(v_urls[0])
                        if clean_v.startswith("http"):
                            author_m = re.search(r'"username"\s*:\s*"([^"]+)"', body) or re.search(
                                r'class="UsernameText"[^>]*>([^<]+)<', body
                            )
                            author = _decode_json_str(author_m.group(1)).strip() if author_m else "Instagram Creator"
                            cap_m = re.search(r'class="Caption"[^>]*>.*?<br\s*/?>(.*?)</div>', body, re.S)
                            cap_txt = re.sub(r"<[^>]+>", "", cap_m.group(1)).strip() if cap_m else ""
                            dur_m = re.search(r'"video_duration"\s*:\s*([0-9.]+)', body)
                            dur_str = format_duration(float(dur_m.group(1))) if dur_m else "N/A"
                            return {
                                "title": html.unescape(cap_txt)[:120] or f"Video by {author}",
                                "author": author,
                                "duration": dur_str,
                                "items": [{"type": "video", "url": clean_v}],
                            }, ""
                    if "login" in str(resp.url).lower() or "Watch on Instagram" in body:
                        errs.append("IG Embed: Post restricted / embed disabled")
                        break
                    errs.append("IG Embed: No video_url in embed HTML")
                else:
                    errs.append(f"IG Embed HTTP {resp.status}")
        except Exception as exc:
            errs.append(f"IG Embed: {_clean_err(exc, 80)}")

    gql_headers = {
        "User-Agent": DEFAULT_UA,
        "X-IG-App-ID": "936619743392459",
        "X-ASBD-ID": "129477",
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "*/*",
        "Referer": f"https://www.instagram.com/p/{shortcode}/",
    }
    gql_data = {
        "variables": json.dumps({"shortcode": shortcode}),
        "doc_id": "8845758582119845",
    }
    try:
        async with session.post(
            "https://www.instagram.com/graphql/query",
            data=gql_data,
            headers=gql_headers,
            timeout=aiohttp.ClientTimeout(total=7),
        ) as resp:
            if resp.status == 200:
                res_json = await resp.json(content_type=None)
                media = (res_json.get("data") or {}).get("xdt_shortcode_media")
                if media:
                    items = []
                    edges = (media.get("edge_sidecar_to_children") or {}).get("edges") or []
                    if edges:
                        for edge in edges:
                            node = edge.get("node") or {}
                            if node.get("is_video") and node.get("video_url"):
                                items.append({"type": "video", "url": node["video_url"]})
                            elif node.get("display_url"):
                                items.append({"type": "photo", "url": node["display_url"]})
                    elif media.get("is_video") and media.get("video_url"):
                        items.append({"type": "video", "url": media["video_url"]})
                    elif media.get("display_url"):
                        items.append({"type": "photo", "url": media["display_url"]})

                    if items:
                        author = (media.get("owner") or {}).get("username") or "Instagram Creator"
                        cap_edges = (media.get("edge_media_to_caption") or {}).get("edges") or []
                        cap_text = cap_edges[0].get("node", {}).get("text", "") if cap_edges else "Instagram Post"
                        dur_str = format_duration(media.get("video_duration"))
                        return {
                            "title": cap_text.strip()[:100] or "Instagram Media",
                            "author": author,
                            "duration": dur_str,
                            "items": items,
                        }, ""
                errs.append("IG GraphQL: Empty media (IP/login blocked)")
            else:
                errs.append(f"IG GraphQL HTTP {resp.status}")
    except Exception as exc:
        errs.append(f"IG GraphQL: {_clean_err(exc, 80)}")

    cobalt_res, cobalt_err = await _fetch_cobalt_api(session, target, audio_only=audio_only)
    if cobalt_res:
        return cobalt_res, ""
    if _get_cobalt_instances():
        errs.append(f"Cobalt: {cobalt_err}")

    fixers = (
        f"https://www.instagramez.com/reel/{shortcode}",
        f"https://www.kkinstagram.com/reel/{shortcode}",
    )
    bot_hdrs = {"User-Agent": "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)"}
    for f_url in fixers:
        try:
            async with session.get(f_url, headers=bot_hdrs, timeout=aiohttp.ClientTimeout(total=6)) as resp:
                if resp.status == 200:
                    text_html = await resp.text()
                    v_match = re.search(
                        r'<meta\s+(?:property="og:video(?::secure_url)?"|name="twitter:player:stream")\s+content="([^"]+)"',
                        text_html,
                    )
                    if v_match:
                        return {
                            "title": "Instagram Video",
                            "author": "Instagram Creator",
                            "items": [{"type": "video", "url": html.unescape(v_match.group(1))}],
                        }, ""
                    img_match = re.search(r'<meta\s+property="og:image"\s+content="([^"]+)"', text_html)
                    if img_match and "instagram" in img_match.group(1).lower():
                        return {
                            "title": "Instagram Photo",
                            "author": "Instagram Creator",
                            "items": [{"type": "photo", "url": html.unescape(img_match.group(1))}],
                        }, ""
                errs.append(f"{urlparse(f_url).netloc}: HTTP {resp.status} / no media meta")
        except Exception as exc:
            errs.append(f"{urlparse(f_url).netloc}: {_clean_err(exc, 60)}")

    return None, " | ".join(errs)


async def _fetch_facebook_direct_api(session: aiohttp.ClientSession, url: str) -> tuple:
    errs = []
    target = url
    if "fb.watch" in target.lower() or "/share/" in target.lower():
        target = await _resolve_redirects(session, target)

    fb_headers = {
        "User-Agent": DEFAULT_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-Mode": "navigate",
    }
    try:
        async with session.get(target, headers=fb_headers, timeout=aiohttp.ClientTimeout(total=9)) as resp:
            if resp.status == 200:
                body = await resp.text()
                patterns = (
                    r'"browser_native_hd_url"\s*:\s*"([^"]+)"',
                    r'"playable_url_quality_hd"\s*:\s*"([^"]+)"',
                    r'"browser_native_sd_url"\s*:\s*"([^"]+)"',
                    r'"playable_url"\s*:\s*"([^"]+)"',
                )
                found_url = ""
                q_lbl = "HD Video"
                for idx, pat in enumerate(patterns):
                    m = re.search(pat, body)
                    if m:
                        raw = _decode_json_str(m.group(1))
                        if raw.startswith("http"):
                            found_url = raw
                            q_lbl = "HD Video" if idx < 2 else "SD Video"
                            break

                if found_url:
                    title_m = re.search(r'<meta\s+property="og:title"\s+content="([^"]+)"', body) or re.search(
                        r"<title[^>]*>([^<]+)</title>", body
                    )
                    title = html.unescape(title_m.group(1)).strip() if title_m else "Facebook Video"

                    author = ""
                    author_patterns = (
                        r'"owning_profile"\s*:\s*\{[^}]*"name"\s*:\s*"([^"]+)"',
                        r'"video_owner"\s*:\s*\{[^}]*"name"\s*:\s*"([^"]+)"',
                        r'"ownerName"\s*:\s*"([^"]+)"',
                        r'"actors"\s*:\s*\[\s*\{[^}]*"name"\s*:\s*"([^"]+)"',
                        r'"author_name"\s*:\s*"([^"]+)"',
                        r'"short_name"\s*:\s*"([^"]+)"',
                    )
                    for apat in author_patterns:
                        am = re.search(apat, body)
                        if am:
                            cand = _decode_json_str(am.group(1)).strip()
                            if cand and cand.lower() not in ("facebook", "reel", "watch"):
                                author = cand
                                break

                    if not author and " | " in title:
                        segs = [s.strip() for s in title.split(" | ") if s.strip()]
                        if len(segs) >= 3 and segs[-1].lower() not in ("facebook", "reels"):
                            author = segs[-1]
                        elif len(segs) == 2 and not re.search(r"\bviews?\b", segs[1], re.I) and segs[1].lower() != "facebook":
                            author = segs[1]
                    elif not author and " - " in title:
                        parts = title.rsplit(" - ", 1)
                        tail = parts[1].replace("| Facebook", "").strip()
                        if tail and tail.lower() != "facebook":
                            author = tail

                    clean_title = re.sub(r"^\d[\d.,KMB]*\s+views\s*[·•]\s*\d[\d.,KMB]*\s+reactions\s*\|\s*", "", title, flags=re.I).strip()
                    clean_title = re.sub(r"\s*\|\s*Facebook\s*$", "", clean_title, flags=re.I).strip()

                    dur_str = "N/A"
                    dur_m = re.search(r'"playable_duration_in_ms"\s*:\s*(\d+)', body)
                    if dur_m:
                        dur_str = format_duration(int(dur_m.group(1)) / 1000.0)

                    return {
                        "title": (clean_title or title)[:120],
                        "author": (author or "Facebook Creator")[:60],
                        "duration": dur_str,
                        "quality": q_lbl,
                        "items": [{"type": "video", "url": found_url}],
                    }, ""
                errs.append("FB HTML: No playable_url / native_url (may require login or yt-dlp)")
            else:
                errs.append(f"FB HTML HTTP {resp.status}")
    except Exception as exc:
        errs.append(f"FB HTML: {_clean_err(exc, 80)}")

    return None, " | ".join(errs)


async def _fetch_youtube_invidious_api(session: aiohttp.ClientSession, url: str, audio_only: bool = False) -> tuple:
    vid_id = _extract_youtube_id(url)
    if not vid_id:
        return None, "Invalid YouTube video ID"

    headers = {"User-Agent": DEFAULT_UA}

    async def query_host(host: str):
        netloc = urlparse(host).netloc
        try:
            api_url = f"{host}/api/v1/videos/{vid_id}"
            async with session.get(api_url, headers=headers, timeout=aiohttp.ClientTimeout(total=4)) as resp:
                if resp.status != 200:
                    return None, f"{netloc}: HTTP {resp.status}"
                data = await resp.json(content_type=None)
                title = data.get("title") or "YouTube Video"
                author = data.get("author") or "YouTube Creator"
                dur = format_duration(data.get("lengthSeconds"))

                if audio_only:
                    af = data.get("adaptiveFormats") or []
                    audio_streams = [
                        s for s in af
                        if str(s.get("type", "")).startswith("audio/") and s.get("url")
                    ]
                    if audio_streams:
                        best_a = sorted(audio_streams, key=lambda x: int(x.get("bitrate") or 0), reverse=True)[0]
                        return {
                            "title": title,
                            "author": author,
                            "duration": dur,
                            "items": [{"type": "audio", "url": best_a["url"]}],
                        }, ""

                formats = data.get("formatStreams") or []
                if formats:
                    mp4_streams = [
                        s for s in formats
                        if s.get("url") and "mp4" in str(s.get("type", "")).lower()
                    ]
                    target_list = mp4_streams if mp4_streams else formats
                    best_v = sorted(
                        target_list,
                        key=lambda x: int(str(x.get("resolution", "0")).rstrip("p") or 0),
                        reverse=True,
                    )[0]
                    return {
                        "title": title,
                        "author": author,
                        "duration": dur,
                        "items": [{"type": "video", "url": best_v["url"]}],
                    }, ""
                return None, f"{netloc}: no streams"
        except Exception as exc:
            return None, f"{netloc}: {_clean_err(exc, 45)}"

    results = await asyncio.gather(*(query_host(h) for h in INVIDIOUS_HOSTS))
    errs = []
    for bundle, err in results:
        if bundle:
            return bundle, ""
        if err:
            errs.append(err)
    return None, " | ".join(errs)


async def _fetch_twitter_api(session: aiohttp.ClientSession, url: str) -> tuple:
    errs = []
    try:
        parsed = urlparse(url)
        path = parsed.path.strip("/")
        endpoints = (
            f"https://api.fxtwitter.com/{path}",
            f"https://api.vxtwitter.com/{path}",
        )
        headers = {"User-Agent": DEFAULT_UA}

        for ep in endpoints:
            try:
                async with session.get(ep, headers=headers, timeout=aiohttp.ClientTimeout(total=7)) as resp:
                    if resp.status == 200:
                        data = await resp.json(content_type=None)
                        tweet = data.get("tweet") or data
                        media_obj = tweet.get("media") or {}
                        videos = media_obj.get("videos") or []
                        photos = media_obj.get("photos") or []
                        items = []
                        dur_str = "N/A"

                        for v in videos:
                            if v.get("url"):
                                items.append({"type": "video", "url": v["url"]})
                                if dur_str == "N/A" and v.get("duration"):
                                    dur_str = format_duration(v["duration"])
                        for p in photos:
                            if p.get("url"):
                                items.append({"type": "photo", "url": p["url"]})

                        if not items and tweet.get("video_url"):
                            items.append({"type": "video", "url": tweet["video_url"]})
                        if not items and tweet.get("mediaURLs"):
                            for u in tweet["mediaURLs"]:
                                u_low = u.lower()
                                is_img = any(u_low.endswith(x) or x in u_low for x in (".jpg", ".jpeg", ".png", ".webp"))
                                items.append({"type": "photo" if is_img else "video", "url": u})

                        if items:
                            author = (tweet.get("author") or {}).get("name") or tweet.get("user_name") or "Twitter User"
                            title = tweet.get("text") or "Twitter Post"
                            return {
                                "title": title.strip()[:100],
                                "author": author,
                                "duration": dur_str,
                                "items": items,
                            }, ""
                        errs.append(f"{urlparse(ep).netloc}: No media in post")
                    else:
                        errs.append(f"{urlparse(ep).netloc}: HTTP {resp.status}")
            except Exception as exc:
                errs.append(f"{urlparse(ep).netloc}: {_clean_err(exc, 60)}")
    except Exception as exc:
        errs.append(f"Twitter parse error: {_clean_err(exc, 60)}")
    return None, " | ".join(errs)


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
    ytdlp_ver = getattr(yt_dlp.version, "__version__", "unknown")
    ff_stat = "OK" if _has_ffmpeg() else "Missing"
    js_rt = _detect_js_runtime()
    js_stat = next(iter(js_rt.keys())) if js_rt else "Missing"
    ck_stat = "Loaded" if _get_cookie_file(platform) else "None"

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
        lines.append("└─ <code>No downloadable stream returned by any engine.</code>")

    env_line = (
        f"<code>yt-dlp {html.escape(ytdlp_ver)} • FFmpeg: {ff_stat} • "
        f"JS: {js_stat} • Cookies: {ck_stat}</code>"
    )

    hint = ""
    joined = " ".join(errors).lower()
    if ytdlp_ver < "2026":
        hint = "\n<blockquote>💡 <b>Reason:</b> Server <code>yt-dlp</code> is outdated. Run <code>pip install -U -r requirements.txt</code> &amp; restart.</blockquote>"
    elif "sign in to confirm" in joined or "bot" in joined or "cookies" in joined or "login" in joined or ("player response" in joined and ck_stat == "None"):
        hint = f"\n<blockquote>💡 <b>Reason:</b> {p_name} blocked datacenter IP. Add fresh <code>YT_COOKIES</code> in server env (or <code>YT_PROXY</code> / <code>COBALT_API_URLS</code>).</blockquote>"
    elif "ffmpeg" in joined:
        hint = "\n<blockquote>💡 <b>Reason:</b> Server is missing <code>ffmpeg</code> to merge video &amp; audio.</blockquote>"
    elif "js runtime" in joined or "deno" in joined or js_stat == "Missing":
        hint = "\n<blockquote>💡 <b>Reason:</b> Server is missing <code>deno</code>/<code>node</code> for YouTube JS solver.</blockquote>"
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
            f"Resolving {platform.title()} stream...",
            12,
            force=True,
        )
        await send_chat_action(chat_id, chat_action_name)

        multi_bundle = None

        if platform == "tiktok":
            multi_bundle, err = await _fetch_tiktok_api(session, target_url, audio_only=audio_only)
            if err:
                error_trace.append(f"Primary API: {err}")

        elif platform == "instagram" and not audio_only:
            multi_bundle, err = await _fetch_instagram_direct_api(session, target_url, audio_only=False)
            if err:
                error_trace.append(f"IG APIs: {err}")

        elif platform == "twitter" and not audio_only:
            multi_bundle, err = await _fetch_twitter_api(session, target_url)
            if err:
                error_trace.append(f"X APIs: {err}")
                multi_bundle, c_err = await _fetch_cobalt_api(session, target_url, audio_only=False)
                if c_err and _get_cobalt_instances():
                    error_trace.append(f"Cobalt: {c_err}")

        elif platform == "facebook" and not audio_only:
            multi_bundle, err = await _fetch_facebook_direct_api(session, target_url)
            if err:
                error_trace.append(f"FB Direct: {err}")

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
            album_title = multi_bundle.get("title") or "Media Album"
            album_author = multi_bundle.get("author") or "Creator"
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
                        if not await asyncio.to_thread(is_safe_public_url, it["url"]):
                            return (idx, it["type"], None, "Blocked URL")
                        async with session.get(
                            it["url"],
                            headers={"User-Agent": DEFAULT_UA},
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
                    if multi_bundle.get("music"):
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
        fallback_direct_url = ""
        if multi_bundle:
            video_title = multi_bundle.get("title") or video_title
            author_name = multi_bundle.get("author") or author_name
            duration_text = multi_bundle.get("duration") or duration_text
        quality_label = "MP3 Audio" if audio_only else ((multi_bundle.get("quality") or "HD Video") if multi_bundle else "HD Video")
        music_url = multi_bundle.get("music", "") if multi_bundle else ""
        extra_qualities = []
        stream_headers = {"User-Agent": DEFAULT_UA}

        if multi_bundle and multi_bundle.get("items"):
            video_download_url = multi_bundle["items"][0].get("url", "")
            fallback_direct_url = video_download_url

        if not video_download_url and platform != "youtube":
            await update_status(video_title[:45], "Extracting streams via yt-dlp engine...", 28, force=True)
            info, ytdlp_info_err = await asyncio.to_thread(_extract_ytdlp_info, target_url, audio_only)
            if info:
                if info.get("entries"):
                    info = info["entries"][0]
                video_title = (info.get("title") or video_title).strip()
                author_name = info.get("uploader") or info.get("channel") or author_name
                if info.get("duration"):
                    duration_text = format_duration(info.get("duration"))
                picked_url, picked_q, picked_headers = _pick_direct_http_format(info, audio_only=audio_only)
                fallback_direct_url = picked_url
                video_download_url = picked_url
                if picked_headers:
                    stream_headers.update(picked_headers)
                elif info.get("http_headers"):
                    stream_headers.update(info["http_headers"])
                if picked_q:
                    quality_label = picked_q

                for f in info.get("formats") or []:
                    u = f.get("url") or ""
                    if (
                        u
                        and str(f.get("protocol", "")).startswith("http")
                        and ".m3u8" not in u.lower()
                        and f.get("vcodec") not in (None, "none")
                        and f.get("acodec") not in (None, "none")
                        and f.get("height")
                    ):
                        extra_qualities.append((f.get("height"), u))
                if not music_url:
                    audio_u, _, _ = _pick_direct_http_format(info, audio_only=True)
                    music_url = audio_u
            else:
                error_trace.append(f"yt-dlp extract: {ytdlp_info_err}")

        media_bytes = None
        media_ext = "mp3" if audio_only else "mp4"
        oversized = False
        known_mb = None

        if video_download_url and await asyncio.to_thread(is_safe_public_url, video_download_url):
            await update_status(video_title[:45], "Downloading stream...", 45, force=True)
            await send_chat_action(chat_id, chat_action_name)
            try:
                dl_start = time.time()
                chunks = []
                received_bytes = 0
                async with session.get(
                    video_download_url,
                    headers=stream_headers,
                    timeout=aiohttp.ClientTimeout(total=50),
                ) as video_resp:
                    if video_resp.status in (200, 206):
                        ctype = (video_resp.headers.get("Content-Type") or "").lower()
                        if "mpegurl" in ctype or "text/html" in ctype:
                            error_trace.append(f"Direct stream rejected (Content-Type: {ctype})")
                        else:
                            content_length = int(video_resp.headers.get("Content-Length") or 0)
                            if content_length > config.MAX_UPLOAD_BYTES:
                                oversized = True
                                known_mb = content_length / (1024 * 1024)
                            else:
                                async for chunk in video_resp.content.iter_chunked(65536):
                                    received_bytes += len(chunk)
                                    if received_bytes > config.MAX_UPLOAD_BYTES:
                                        oversized = True
                                        known_mb = (content_length or received_bytes) / (1024 * 1024)
                                        chunks.clear()
                                        break
                                    chunks.append(chunk)
                                    if content_length > 0:
                                        dl_percent = 45.0 + (received_bytes / content_length) * 45.0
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
                        error_trace.append(f"Direct stream HTTP {video_resp.status}")
            except Exception as exc:
                error_trace.append(f"Direct stream error: {_clean_err(exc, 100)}")
                media_bytes = None

        if media_bytes is None and not oversized:
            await update_status(video_title[:45], "Downloading & merging via yt-dlp engine...", 58, force=True)
            await send_chat_action(chat_id, chat_action_name)
            media_bytes, dl_info, dl_ext, dl_err = await asyncio.to_thread(_download_ytdlp_file, target_url, audio_only)
            if dl_ext:
                media_ext = dl_ext
            if dl_info:
                video_title = (dl_info.get("title") or video_title).strip()
                author_name = dl_info.get("uploader") or dl_info.get("channel") or author_name
                if duration_text == "N/A" and dl_info.get("duration"):
                    duration_text = format_duration(dl_info.get("duration"))
                if not fallback_direct_url:
                    fb_u, _, _ = _pick_direct_http_format(dl_info, audio_only=audio_only)
                    if fb_u:
                        fallback_direct_url = fb_u
                fsize = dl_info.get("filesize") or dl_info.get("filesize_approx") or 0
                if media_bytes is None and fsize > config.MAX_UPLOAD_BYTES:
                    oversized = True
                    known_mb = fsize / (1024 * 1024)
            if dl_err:
                if "exceeds" in dl_err.lower():
                    oversized = True
                    m_sz = re.search(r"([0-9.]+)\s*MB", dl_err)
                    if m_sz:
                        known_mb = float(m_sz.group(1))
                error_trace.append(f"yt-dlp: {dl_err}")

        if media_bytes is None and not oversized and platform == "youtube":
            await update_status(video_title[:45], "Trying YouTube backup APIs...", 78, force=True)
            yt_bk, c_err = await _fetch_cobalt_api(session, target_url, audio_only=audio_only)
            if not yt_bk and _get_cobalt_instances():
                error_trace.append(f"Cobalt: {c_err}")
            if not yt_bk:
                yt_bk, inv_err = await _fetch_youtube_invidious_api(session, target_url, audio_only=audio_only)
                if inv_err:
                    error_trace.append(f"Invidious: {inv_err}")

            if yt_bk and yt_bk.get("items"):
                bk_url = yt_bk["items"][0]["url"]
                video_title = yt_bk.get("title") or video_title
                author_name = yt_bk.get("author") or author_name
                if duration_text == "N/A" and yt_bk.get("duration"):
                    duration_text = yt_bk["duration"]
                if not fallback_direct_url:
                    fallback_direct_url = bk_url
                if await asyncio.to_thread(is_safe_public_url, bk_url):
                    try:
                        async with session.get(bk_url, headers={"User-Agent": DEFAULT_UA}, timeout=aiohttp.ClientTimeout(total=40)) as br:
                            if br.status in (200, 206):
                                clen = int(br.headers.get("Content-Length") or 0)
                                if clen > config.MAX_UPLOAD_BYTES:
                                    oversized = True
                                    known_mb = clen / (1024 * 1024)
                                else:
                                    raw_b = await br.read()
                                    if len(raw_b) > config.MAX_UPLOAD_BYTES:
                                        oversized = True
                                        known_mb = len(raw_b) / (1024 * 1024)
                                    else:
                                        media_bytes = raw_b
                            else:
                                error_trace.append(f"YT backup stream HTTP {br.status}")
                    except Exception as exc:
                        error_trace.append(f"YT backup stream: {_clean_err(exc, 80)}")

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

        direct_btn_url = video_download_url or fallback_direct_url
        if oversized and direct_btn_url:
            if status_msg_id:
                await delete_message(chat_id, status_msg_id)
            size_label = f"{known_mb:.1f} MB" if known_mb else f">{config.MAX_UPLOAD_MB} MB"
            buttons = [[{"text": f"📥 {quality_label} ({size_label})", "url": direct_btn_url, "style": "success"}]]
            seen_h = set()
            for h, u in sorted(extra_qualities, key=lambda x: x[0], reverse=True):
                if h not in seen_h and u != direct_btn_url and len(buttons) < 4:
                    seen_h.add(h)
                    buttons.append([{"text": f"📥 Download {h}p", "url": u, "style": "primary"}])
            if music_url and not audio_only:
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
        if music_url and not audio_only:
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
        logger.warning("Media download error: %s", redact_secret(str(exc)))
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
