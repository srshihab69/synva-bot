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
import subprocess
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

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

GENERIC_AUTHORS = {
    "",
    "creator",
    "unknown",
    "na",
    "n/a",
    "none",
    "null",
    "user",
    "instagram creator",
    "facebook creator",
    "tiktok creator",
    "twitter user",
    "pinterest creator",
    "reddit user",
    "youtube",
}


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


def _clean_author(name: object, fallback: str = "") -> str:
    if name is None:
        return fallback
    txt = html.unescape(str(name)).strip()
    txt = re.sub(r"\s+", " ", txt)
    if not txt or txt.lower() in GENERIC_AUTHORS:
        return fallback
    return txt[:60]


def _parse_duration_seconds(val: object) -> float:
    if val is None or isinstance(val, bool):
        return 0.0
    if isinstance(val, (int, float)):
        return float(val) if 0 < val <= 86400 else 0.0
    s = str(val).strip()
    if not s or s.upper() == "N/A":
        return 0.0
    iso_m = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?$", s, re.I)
    if iso_m and any(iso_m.groups()):
        h = int(iso_m.group(1) or 0)
        mn = int(iso_m.group(2) or 0)
        sc = float(iso_m.group(3) or 0)
        tot = h * 3600 + mn * 60 + sc
        return tot if 0 < tot <= 86400 else 0.0
    if ":" in s:
        parts = s.split(":")
        if 2 <= len(parts) <= 3:
            try:
                nums = [float(p) for p in parts]
                if len(nums) == 2:
                    tot = nums[0] * 60 + nums[1]
                else:
                    tot = nums[0] * 3600 + nums[1] * 60 + nums[2]
                return tot if 0 < tot <= 86400 else 0.0
            except Exception:
                return 0.0
    try:
        tot = float(s)
        return tot if 0 < tot <= 86400 else 0.0
    except Exception:
        return 0.0


def _format_exact_duration(val: object) -> str:
    secs = _parse_duration_seconds(val)
    if secs <= 0:
        return "N/A"
    rounded = int(round(secs))
    if rounded <= 0:
        rounded = 1
    return format_duration(rounded)


def _probe_mp4_duration(data: bytes) -> str:
    if not data or len(data) < 40:
        return "N/A"
    chunks = [data[:524288]]
    if len(data) > 524288:
        chunks.append(data[-524288:])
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
                    if 0.1 <= secs <= 86400:
                        return _format_exact_duration(secs)
            except Exception:
                pass
            start = idx + 4
    return "N/A"


def _probe_media_bytes(data: bytes, ext: str = "mp4") -> dict:
    res = {"duration": "N/A", "has_audio": None, "audio_codec": "", "video_codec": "", "container": ""}
    if not data:
        return res
    ff = _get_ffmpeg_path()
    if ff:
        uid = uuid.uuid4().hex[:10]
        tmp_path = f"/tmp/sv_probe_{uid}.{ext or 'mp4'}"
        try:
            with open(tmp_path, "wb") as f:
                f.write(data)
            proc = subprocess.run(
                [ff, "-hide_banner", "-i", tmp_path],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=15,
            )
            stderr_txt = (proc.stderr or b"").decode("utf-8", errors="ignore")
            dur_m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", stderr_txt)
            if dur_m:
                total_s = int(dur_m.group(1)) * 3600 + int(dur_m.group(2)) * 60 + float(dur_m.group(3))
                if total_s > 0:
                    res["duration"] = _format_exact_duration(total_s)
            has_vid = re.search(r"Stream #\d+:\d+.*?:\s*Video:\s*([a-zA-Z0-9_]+)", stderr_txt)
            has_aud = re.search(r"Stream #\d+:\d+.*?:\s*Audio:\s*([a-zA-Z0-9_]+)", stderr_txt)
            inp_m = re.search(r"Input #0,\s*([^,]+),", stderr_txt)
            if inp_m:
                res["container"] = inp_m.group(1).strip().lower()
            if has_vid:
                res["video_codec"] = has_vid.group(1).lower()
                res["has_audio"] = bool(has_aud)
            if has_aud:
                res["audio_codec"] = has_aud.group(1).lower()
                res["has_audio"] = True
        except Exception:
            pass
        finally:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except Exception:
                pass
    if res["duration"] == "N/A":
        res["duration"] = _probe_mp4_duration(data)
    if res["has_audio"] is None and len(data) > 64:
        head_tail = data[:524288] + (data[-524288:] if len(data) > 524288 else b"")
        if b"vide" in head_tail:
            res["has_audio"] = b"soun" in head_tail
    return res


def _fix_mp4_audio_if_needed(data: bytes, probe: dict, ext: str = "mp4") -> tuple:
    ff = _get_ffmpeg_path()
    if not ff or not data:
        return data, ext
    a_codec = (probe.get("audio_codec") or "").lower()
    v_codec = (probe.get("video_codec") or "").lower()
    container = (probe.get("container") or "").lower()
    needs_audio_fix = bool(a_codec and a_codec not in ("aac", "mp3"))
    needs_container_fix = ext != "mp4" or ("mp4" not in container and "mov" not in container and container != "")
    if not needs_audio_fix and not needs_container_fix:
        return data, ext
    uid = uuid.uuid4().hex[:10]
    in_path = f"/tmp/sv_fix_in_{uid}.{ext or 'mp4'}"
    out_path = f"/tmp/sv_fix_out_{uid}.mp4"
    try:
        with open(in_path, "wb") as f:
            f.write(data)
        cmd = [ff, "-y", "-i", in_path]
        if v_codec in ("h264", "avc", "avc1", "hevc", "h265") or not v_codec:
            cmd += ["-c:v", "copy"]
        else:
            cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23"]
        if a_codec in ("aac", "mp3"):
            cmd += ["-c:a", "copy"]
        elif probe.get("has_audio"):
            cmd += ["-c:a", "aac", "-b:a", "192k"]
        else:
            cmd += ["-an"]
        cmd += ["-movflags", "+faststart", out_path]
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=45, check=True)
        if os.path.exists(out_path) and os.path.getsize(out_path) > 0:
            with open(out_path, "rb") as f:
                return f.read(), "mp4"
    except Exception:
        pass
    finally:
        for p in (in_path, out_path):
            try:
                if os.path.exists(p):
                    os.remove(p)
            except Exception:
                pass
    return data, ext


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
            [ff, "-y", "-i", in_path, "-vn", "-c:a", "libmp3lame", "-b:a", "192k", "-threads", "0", "-f", "mp3", out_path],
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


def _merge_av_urls_ffmpeg(video_url: str, audio_url: str) -> bytes:
    ff = _get_ffmpeg_path()
    if not ff:
        return None
    uid = uuid.uuid4().hex[:10]
    out_path = f"/tmp/sv_merge_{uid}.mp4"
    try:
        subprocess.run(
            [
                ff,
                "-y",
                "-user_agent",
                DEFAULT_UA,
                "-i",
                video_url,
                "-user_agent",
                DEFAULT_UA,
                "-i",
                audio_url,
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-shortest",
                "-movflags",
                "+faststart",
                out_path,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=60,
            check=True,
        )
        if os.path.exists(out_path) and os.path.getsize(out_path) <= config.MAX_UPLOAD_BYTES:
            with open(out_path, "rb") as f:
                return f.read()
    except Exception:
        pass
    finally:
        try:
            if os.path.exists(out_path):
                os.remove(out_path)
        except Exception:
            pass
    return None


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
    cleaned = raw_cookies.replace("\r\n", "\n")
    if "\\n" in cleaned and cleaned.count("\n") <= 1:
        cleaned = cleaned.replace("\\n", "\n").replace("\\t", "\t")
    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:12]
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
            f.write(cleaned)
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


def _get_apify_token() -> str:
    for key in ("synva_api", "SYNVA_API", "synva_downloader_api", "APIFY_TOKEN"):
        val = getattr(config, key, "") or os.getenv(key, "")
        if val and str(val).strip():
            return str(val).strip()
    return ""


def _get_apify_actor_id() -> str:
    raw = getattr(config, "APIFY_ACTOR_ID", "") or os.getenv("APIFY_ACTOR_ID", "")
    return (raw.strip() or "streamers~youtube-video-downloader").replace("/", "~")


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


def _extract_instagram_shortcode(url: str) -> str:
    m = re.search(r"(?:instagram\.com|instagr\.am)/(?:reel|reels|p|tv)/([A-Za-z0-9_-]+)", url)
    return m.group(1) if m else ""


def _extract_youtube_id(url: str) -> str:
    m = re.search(
        r"(?:youtube\.com/(?:watch\?v=|shorts/|embed/|live/|v/)|youtu\.be/)([A-Za-z0-9_-]{11})",
        url,
    )
    return m.group(1) if m else ""


def _extract_handle_from_url(url: str, platform: str) -> str:
    if platform == "tiktok":
        m = re.search(r"tiktok\.com/@([A-Za-z0-9_.-]+)", url)
        if m:
            return m.group(1)
    elif platform == "twitter":
        m = re.search(r"(?:twitter\.com|x\.com)/([A-Za-z0-9_]+)/status", url)
        if m and m.group(1).lower() not in ("i", "intent"):
            return m.group(1)
    elif platform == "reddit":
        m = re.search(r"reddit\.com/(r/[A-Za-z0-9_]+|u/[A-Za-z0-9_-]+)", url)
        if m:
            return m.group(1)
    elif platform == "facebook":
        m = re.search(r"facebook\.com/([A-Za-z0-9.]+)/videos", url)
        if m and m.group(1).lower() not in ("watch", "reel", "share"):
            return m.group(1)
    return ""


def _build_ydl_opts(
    fmt: str,
    flat: bool = False,
    outtmpl: str = None,
    url: str = "",
    ydl_logger: _YdlLogger = None,
    use_cookies: bool = True,
    size_guard: bool = False,
) -> dict:
    platform = _detect_platform(url) if url else "generic"
    opts = {
        "quiet": True,
        "no_warnings": ydl_logger is None,
        "noplaylist": True,
        "skip_download": outtmpl is None,
        "format": fmt,
        "geo_bypass": True,
        "nocheckcertificate": True,
        "socket_timeout": 10,
        "retries": 2,
        "fragment_retries": 3,
        "concurrent_fragment_downloads": 8,
        "http_chunk_size": 2097152,
        "http_headers": {"User-Agent": DEFAULT_UA},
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

    cookie_loaded = False
    if use_cookies:
        cookie_file = _get_cookie_file(platform)
        if cookie_file and os.path.exists(cookie_file):
            opts["cookiefile"] = cookie_file
            cookie_loaded = True

    if platform == "youtube" and not cookie_loaded:
        opts["extractor_args"] = {"youtube": {"player_client": ["android", "ios", "web"]}}
    return opts


def _extract_ytdlp_info(url: str, audio_only: bool = False) -> tuple:
    has_ff = _has_ffmpeg()
    if audio_only:
        fmt = "bestaudio[ext=m4a][filesize<?45M]/bestaudio[filesize<?45M]/bestaudio[ext=m4a]/bestaudio/18"
    elif has_ff:
        fmt = (
            "best[ext=mp4][vcodec!=none][acodec!=none][filesize<?45M]/"
            "bestvideo[ext=mp4][vcodec^=avc][height<=720][filesize<?38M]+bestaudio[ext=m4a][filesize<?10M]/"
            "bestvideo[ext=mp4][height<=720][filesize<?38M]+bestaudio[ext=m4a][filesize<?10M]/"
            "18/"
            "best[ext=mp4][vcodec!=none][acodec!=none]/"
            "bestvideo[height<=720]+bestaudio[ext=m4a]/"
            "bestvideo[height<=720]+bestaudio/"
            "best[vcodec!=none][acodec!=none]/"
            "bestvideo+bestaudio"
        )
    else:
        fmt = (
            "best[ext=mp4][vcodec!=none][acodec!=none][filesize<?45M]/"
            "18/"
            "best[ext=mp4][vcodec!=none][acodec!=none]/"
            "best[vcodec!=none][acodec!=none]"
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
        warns = [w for w in (ydl_log.warnings + ydl_log.errors) if w]
        if warns:
            err = f"{err} | Warn: {warns[-1]}"
        return None, err
    return None, "Empty metadata from extractor"


def _download_ytdlp_file(url: str, audio_only: bool = False) -> tuple:
    uid = uuid.uuid4().hex[:10]
    outtmpl = f"/tmp/sv_{uid}.%(ext)s"
    has_ff = _has_ffmpeg()

    if audio_only:
        fmt = "bestaudio[ext=m4a][filesize<?45M]/bestaudio[filesize<?45M]/bestaudio[ext=m4a]/bestaudio/18"
    elif has_ff:
        fmt = (
            "best[ext=mp4][vcodec!=none][acodec!=none][filesize<?45M]/"
            "bestvideo[ext=mp4][vcodec^=avc][height<=720][filesize<?38M]+bestaudio[ext=m4a][filesize<?10M]/"
            "bestvideo[ext=mp4][height<=720][filesize<?38M]+bestaudio[ext=m4a][filesize<?10M]/"
            "18/"
            "best[ext=mp4][vcodec!=none][acodec!=none]/"
            "bestvideo[height<=720]+bestaudio[ext=m4a]/"
            "bestvideo[height<=720]+bestaudio/"
            "best[vcodec!=none][acodec!=none]/"
            "bestvideo+bestaudio"
        )
    else:
        fmt = (
            "best[ext=mp4][vcodec!=none][acodec!=none][filesize<?45M]/"
            "18/"
            "best[ext=mp4][vcodec!=none][acodec!=none]/"
            "best[vcodec!=none][acodec!=none]"
        )

    info = None
    ydl_log = _YdlLogger()
    try:
        opts = _build_ydl_opts(
            fmt,
            outtmpl=outtmpl,
            url=url,
            ydl_logger=ydl_log,
            use_cookies=True,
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
            return None, info, "", "Engine finished without output file"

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
        warns = [w for w in (ydl_log.warnings + ydl_log.errors) if w]
        if warns:
            err_msg = f"{err_msg} | Warn: {warns[-1]}"
        if not has_ff and "requested format is not available" in err_msg.lower():
            err_msg += " (ffmpeg missing)"
        return None, info, "", err_msg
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
                "channel": _clean_author(entry.get("uploader") or entry.get("channel"), "YouTube"),
                "duration": _format_exact_duration(entry.get("duration")),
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
                        dur_str = _format_exact_duration(iso_dur)
                        views = _format_views(det.get("statistics", {}).get("viewCount"))
                        results.append(
                            {
                                "title": snip.get("title", "YouTube Video"),
                                "channel": _clean_author(snip.get("channelTitle"), "YouTube"),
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


async def _fetch_youtube_meta(session: aiohttp.ClientSession, url: str) -> dict:
    meta = {"title": "", "author": "", "duration": ""}
    vid = _extract_youtube_id(url)
    if config.YT_API_KEY and vid and session is not None:
        try:
            api_url = (
                f"https://www.googleapis.com/youtube/v3/videos"
                f"?part=snippet,contentDetails&id={vid}&key={quote(config.YT_API_KEY)}"
            )
            async with session.get(api_url, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    items = data.get("items") or []
                    if items:
                        snip = items[0].get("snippet") or {}
                        det = items[0].get("contentDetails") or {}
                        meta["title"] = (snip.get("title") or "").strip()
                        meta["author"] = _clean_author(snip.get("channelTitle"))
                        meta["duration"] = _format_exact_duration(det.get("duration"))
                        if meta["author"] and meta["duration"] != "N/A":
                            return meta
        except Exception:
            pass
    if session is not None:
        try:
            oembed_url = f"https://www.youtube.com/oembed?url={quote(url, safe='')}&format=json"
            async with session.get(
                oembed_url,
                headers={"User-Agent": DEFAULT_UA},
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp:
                if resp.status == 200:
                    odata = await resp.json(content_type=None)
                    if isinstance(odata, dict):
                        if not meta["title"]:
                            meta["title"] = (odata.get("title") or "").strip()
                        if not meta["author"]:
                            meta["author"] = _clean_author(odata.get("author_name"))
        except Exception:
            pass
    return meta


async def _fetch_youtube_apify_api(
    session: aiohttp.ClientSession,
    url: str,
    audio_only: bool = False,
    progress_cb=None,
) -> tuple:
    token = _get_apify_token()
    if not token:
        return None, "synva_api env variable is not configured"

    actor_id = _get_apify_actor_id()
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    payload = {
        "videos": [{"url": url}],
        "storeInKVStore": True,
        "preferredQuality": "360p" if audio_only else "720p",
        "preferredFormat": "mp4",
    }

    try:
        async with session.post(
            f"https://api.apify.com/v2/acts/{actor_id}/runs?waitForFinish=60",
            json=payload,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=70),
        ) as resp:
            res_json = await resp.json(content_type=None)
            if resp.status not in (200, 201):
                err_msg = ((res_json or {}).get("error") or {}).get("message") or f"HTTP {resp.status}"
                return None, f"Synva API start failed: {_clean_err(err_msg, 120)}"
            run_data = (res_json or {}).get("data") or {}
            run_id = run_data.get("id")
            dataset_id = run_data.get("defaultDatasetId")
            if not run_id or not dataset_id:
                return None, "Synva API returned empty run ID"

        start_wait = time.time()
        deadline = start_wait + 150
        status = run_data.get("status") or "RUNNING"
        while status not in ("SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT") and time.time() < deadline:
            await asyncio.sleep(1.5)
            elapsed_s = int(time.time() - start_wait)
            if progress_cb is not None:
                pct = min(62.0, 22.0 + (elapsed_s / 60.0) * 40.0)
                await progress_cb(f"Synva API • Processing media ({elapsed_s}s)...", pct)
            async with session.get(
                f"https://api.apify.com/v2/actor-runs/{run_id}",
                headers={"Authorization": f"Bearer {token}"},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as st_resp:
                if st_resp.status == 200:
                    st_json = await st_resp.json(content_type=None)
                    run_info = (st_json or {}).get("data") or {}
                    status = run_info.get("status") or status
                    dataset_id = run_info.get("defaultDatasetId") or dataset_id

        if status != "SUCCEEDED":
            return None, f"Synva API run ended with status: {status}"

        async with session.get(
            f"https://api.apify.com/v2/datasets/{dataset_id}/items?clean=true&limit=1",
            headers={"Authorization": f"Bearer {token}"},
            timeout=aiohttp.ClientTimeout(total=12),
        ) as ds_resp:
            if ds_resp.status != 200:
                return None, f"Synva API dataset HTTP {ds_resp.status}"
            items = await ds_resp.json(content_type=None)

        if not isinstance(items, list) or not items:
            return None, "Synva API returned empty dataset"

        item = items[0] or {}
        dl_url = item.get("downloadedFileUrl") or item.get("url") or item.get("downloadUrl") or ""
        if not dl_url:
            err_detail = item.get("error") or item.get("note") or "No media URL in Synva API output"
            return None, f"Synva API: {_clean_err(err_detail, 120)}"

        raw_dur = item.get("duration") or item.get("lengthSeconds") or item.get("durationSeconds")
        dur_val = _format_exact_duration(raw_dur) if raw_dur else ""
        author_val = _clean_author(
            item.get("channelName")
            or item.get("uploader")
            or item.get("author")
            or item.get("channel")
            or item.get("ownerChannelName")
        )
        return {
            "title": (item.get("title") or item.get("videoTitle") or "").strip(),
            "author": author_val,
            "duration": dur_val,
            "quality": "MP3 Audio" if audio_only else "720p",
            "items": [{"type": "video", "url": dl_url}],
        }, ""
    except Exception as exc:
        return None, f"Synva API error: {_clean_err(exc, 120)}"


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
                        "title": (data.get("filename") or "").rsplit(".", 1)[0],
                        "author": "",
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
                            "author": "",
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
    target = url
    if "vm.tiktok.com" in target.lower() or "vt.tiktok.com" in target.lower():
        target = await _resolve_redirects(session, target)
    try:
        async with session.get(
            f"https://www.tikwm.com/api/?url={quote(target, safe='')}&hd=1",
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
                    author_name = _clean_author(
                        author_info.get("nickname")
                        or author_info.get("unique_id")
                        or _extract_handle_from_url(target, "tiktok")
                    )
                    t_title = (data.get("title") or "TikTok Video").strip()
                    dur_val = _format_exact_duration(data.get("duration"))
                    imgs = data.get("images") or []
                    if imgs and not audio_only:
                        return {
                            "title": t_title,
                            "author": author_name,
                            "items": [{"type": "photo", "url": u} for u in imgs],
                            "music": data.get("music") or "",
                            "duration": dur_val,
                        }, ""
                    v_u = (data.get("music") or "") if audio_only else (data.get("hdplay") or data.get("play") or data.get("wmplay") or "")
                    if v_u:
                        return {
                            "title": t_title,
                            "author": author_name,
                            "items": [{"type": "audio" if audio_only else "video", "url": v_u}],
                            "music": data.get("music") or "",
                            "duration": dur_val,
                        }, ""
                    errs.append("TikWM returned empty media URL")
                else:
                    msg = (api_data or {}).get("msg") if isinstance(api_data, dict) else "Invalid response"
                    errs.append(f"TikWM error: {_clean_err(msg, 100)}")
    except Exception as exc:
        errs.append(f"TikWM exception: {_clean_err(exc, 100)}")

    cobalt_res, cobalt_err = await _fetch_cobalt_api(session, target, audio_only=audio_only)
    if cobalt_res:
        if not cobalt_res.get("author"):
            cobalt_res["author"] = _clean_author(_extract_handle_from_url(target, "tiktok"))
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
        f"https://www.instagram.com/reel/{shortcode}/embed/",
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
                            author_m = (
                                re.search(r'"username"\s*:\s*"([^"]+)"', body)
                                or re.search(r'class="UsernameText"[^>]*>([^<]+)<', body)
                                or re.search(r'"owner"\s*:\s*\{[^}]*"full_name"\s*:\s*"([^"]+)"', body)
                            )
                            author = _clean_author(_decode_json_str(author_m.group(1))) if author_m else ""
                            cap_m = re.search(r'class="Caption"[^>]*>.*?<br\s*/?>(.*?)</div>', body, re.S)
                            cap_txt = re.sub(r"<[^>]+>", "", cap_m.group(1)).strip() if cap_m else ""
                            dur_m = re.search(r'"video_duration"\s*:\s*([0-9.]+)', body)
                            dur_str = _format_exact_duration(float(dur_m.group(1))) if dur_m else "N/A"
                            return {
                                "title": html.unescape(cap_txt)[:120] or (f"Reel by {author}" if author else "Instagram Video"),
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
                        owner = media.get("owner") or {}
                        author = _clean_author(owner.get("username") or owner.get("full_name"))
                        cap_edges = (media.get("edge_media_to_caption") or {}).get("edges") or []
                        cap_text = cap_edges[0].get("node", {}).get("text", "") if cap_edges else "Instagram Post"
                        dur_str = _format_exact_duration(media.get("video_duration"))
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
        f"https://www.ddinstagram.com/reel/{shortcode}",
    )
    bot_hdrs = {"User-Agent": "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)"}
    for f_url in fixers:
        try:
            async with session.get(f_url, headers=bot_hdrs, timeout=aiohttp.ClientTimeout(total=6)) as resp:
                if resp.status == 200:
                    text_html = await resp.text()
                    og_title_m = re.search(r'<meta\s+(?:property="og:title"|name="twitter:title")\s+content="([^"]+)"', text_html)
                    og_desc_m = re.search(r'<meta\s+(?:property="og:description"|name="description")\s+content="([^"]+)"', text_html)
                    parsed_author = ""
                    if og_title_m:
                        t_raw = html.unescape(og_title_m.group(1)).strip()
                        hm = re.search(r"@([A-Za-z0-9_.]+)", t_raw)
                        if hm:
                            parsed_author = _clean_author(hm.group(1))
                        elif " on Instagram" in t_raw:
                            parsed_author = _clean_author(t_raw.split(" on Instagram", 1)[0])
                    parsed_title = html.unescape(og_desc_m.group(1)).strip()[:120] if og_desc_m else ""
                    v_match = re.search(
                        r'<meta\s+(?:property="og:video(?::secure_url)?"|name="twitter:player:stream")\s+content="([^"]+)"',
                        text_html,
                    )
                    if v_match:
                        return {
                            "title": parsed_title or "Instagram Video",
                            "author": parsed_author,
                            "items": [{"type": "video", "url": html.unescape(v_match.group(1))}],
                        }, ""
                    img_match = re.search(r'<meta\s+property="og:image"\s+content="([^"]+)"', text_html)
                    if img_match and "instagram" in img_match.group(1).lower():
                        return {
                            "title": parsed_title or "Instagram Photo",
                            "author": parsed_author,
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
                        r'"page_name"\s*:\s*"([^"]+)"',
                        r'"short_name"\s*:\s*"([^"]+)"',
                    )
                    for apat in author_patterns:
                        am = re.search(apat, body)
                        if am:
                            cand = _clean_author(_decode_json_str(am.group(1)))
                            if cand and cand.lower() not in ("facebook", "reel", "reels", "watch"):
                                author = cand
                                break

                    if not author and " | " in title:
                        segs = [s.strip() for s in title.split(" | ") if s.strip()]
                        if len(segs) >= 3 and segs[-1].lower() not in ("facebook", "reels"):
                            author = _clean_author(segs[-1])
                        elif len(segs) == 2 and not re.search(r"\bviews?\b", segs[1], re.I) and segs[1].lower() != "facebook":
                            author = _clean_author(segs[1])
                    elif not author and " - " in title:
                        parts = title.rsplit(" - ", 1)
                        tail = parts[1].replace("| Facebook", "").strip()
                        if tail and tail.lower() != "facebook":
                            author = _clean_author(tail)

                    if not author:
                        author = _clean_author(_extract_handle_from_url(target, "facebook"))

                    clean_title = re.sub(r"^\d[\d.,KMB]*\s+views\s*[·•]\s*\d[\d.,KMB]*\s+reactions\s*\|\s*", "", title, flags=re.I).strip()
                    clean_title = re.sub(r"\s*\|\s*Facebook\s*$", "", clean_title, flags=re.I).strip()

                    dur_str = "N/A"
                    dur_m = re.search(r'"playable_duration_in_ms"\s*:\s*(\d+)', body)
                    if dur_m:
                        dur_str = _format_exact_duration(int(dur_m.group(1)) / 1000.0)

                    return {
                        "title": (clean_title or title)[:120],
                        "author": author,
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
                                if dur_str == "N/A":
                                    if v.get("duration"):
                                        dur_str = _format_exact_duration(v["duration"])
                                    elif v.get("duration_millis"):
                                        dur_str = _format_exact_duration(float(v["duration_millis"]) / 1000.0)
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
                            author_obj = tweet.get("author") or {}
                            author = _clean_author(
                                author_obj.get("name")
                                or author_obj.get("screen_name")
                                or tweet.get("user_name")
                                or tweet.get("user_screen_name")
                                or _extract_handle_from_url(url, "twitter")
                            )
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


async def _fetch_reddit_direct_api(session: aiohttp.ClientSession, url: str) -> tuple:
    errs = []
    target = url
    if "/s/" in target.lower() or "v.redd.it" in target.lower():
        target = await _resolve_redirects(session, target)
    clean_base = target.split("?", 1)[0].rstrip("/")
    json_url = f"{clean_base}.json"
    headers = {"User-Agent": DEFAULT_UA, "Accept": "application/json"}
    try:
        async with session.get(json_url, headers=headers, timeout=aiohttp.ClientTimeout(total=8)) as resp:
            if resp.status != 200:
                return None, f"Reddit JSON HTTP {resp.status}"
            data = await resp.json(content_type=None)
            if not isinstance(data, list) or not data:
                return None, "Reddit JSON empty"
            children = (((data[0] or {}).get("data") or {}).get("children") or [])
            if not children:
                return None, "Reddit post missing"
            post = (children[0] or {}).get("data") or {}
            title = (post.get("title") or "Reddit Video").strip()[:120]
            author = _clean_author(post.get("author") or post.get("subreddit_name_prefixed"))
            media = post.get("secure_media") or post.get("media") or {}
            rv = media.get("reddit_video") or {}
            v_url = rv.get("fallback_url") or ""
            if not v_url and post.get("crosspost_parent_list"):
                cp = post["crosspost_parent_list"][0] or {}
                cm = cp.get("secure_media") or cp.get("media") or {}
                rv = cm.get("reddit_video") or {}
                v_url = rv.get("fallback_url") or ""
            if not v_url:
                return None, "Reddit post has no video stream"
            dur_str = _format_exact_duration(rv.get("duration"))
            base_video_dir = v_url.rsplit("/", 1)[0]
            audio_candidates = (
                f"{base_video_dir}/DASH_AUDIO_128.mp4",
                f"{base_video_dir}/DASH_AUDIO_64.mp4",
                f"{base_video_dir}/DASH_audio.mp4",
                f"{base_video_dir}/audio",
            )
            found_audio = ""
            if not rv.get("is_gif"):
                for a_url in audio_candidates:
                    try:
                        async with session.head(a_url, headers=headers, timeout=aiohttp.ClientTimeout(total=4)) as aresp:
                            if aresp.status == 200:
                                found_audio = a_url
                                break
                    except Exception:
                        pass
            return {
                "title": title,
                "author": author,
                "duration": dur_str,
                "audio_url": found_audio,
                "items": [{"type": "video", "url": v_url}],
            }, ""
    except Exception as exc:
        errs.append(f"Reddit JSON: {_clean_err(exc, 80)}")
    return None, " | ".join(errs)


async def _fetch_pinterest_direct_api(session: aiohttp.ClientSession, url: str) -> tuple:
    target = url
    if "pin.it" in target.lower():
        target = await _resolve_redirects(session, target)
    headers = {
        "User-Agent": DEFAULT_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    try:
        async with session.get(target, headers=headers, timeout=aiohttp.ClientTimeout(total=8)) as resp:
            if resp.status != 200:
                return None, f"Pinterest HTTP {resp.status}"
            body = await resp.text()
            v_urls = re.findall(r'"url"\s*:\s*"(https:[^"]*v\.pinimg\.com[^"]*\.mp4[^"]*)"', body)
            if not v_urls:
                v_urls = re.findall(r'(https://v\d*\.pinimg\.com/videos/[^\s"\'<>]+\.mp4)', body)
            if not v_urls:
                return None, "Pinterest HTML: No direct MP4 stream found"
            best_v = _decode_json_str(v_urls[0])
            author = ""
            for apat in (
                r'"pinner"\s*:\s*\{[^}]*"full_name"\s*:\s*"([^"]+)"',
                r'"pinner"\s*:\s*\{[^}]*"username"\s*:\s*"([^"]+)"',
                r'"native_creator"\s*:\s*\{[^}]*"full_name"\s*:\s*"([^"]+)"',
            ):
                am = re.search(apat, body)
                if am:
                    author = _clean_author(_decode_json_str(am.group(1)))
                    if author:
                        break
            title_m = re.search(r'<meta\s+(?:property="og:title"|name="twitter:title")\s+content="([^"]+)"', body)
            title = html.unescape(title_m.group(1)).strip()[:120] if title_m else "Pinterest Video"
            dur_str = "N/A"
            dur_m = re.search(r'"duration"\s*:\s*(\d+(?:\.\d+)?)', body)
            if dur_m:
                raw_d = float(dur_m.group(1))
                dur_str = _format_exact_duration(raw_d / 1000.0 if raw_d > 1000 else raw_d)
            return {
                "title": title,
                "author": author,
                "duration": dur_str,
                "items": [{"type": "video", "url": best_v}],
            }, ""
    except Exception as exc:
        return None, f"Pinterest HTML: {_clean_err(exc, 80)}"


async def _fast_download_url(
    session: aiohttp.ClientSession,
    url: str,
    headers: dict,
    dl_limit: int,
    progress_cb=None,
) -> tuple:
    dl_start = time.time()
    content_length = 0
    accept_ranges = False
    try:
        async with session.head(
            url,
            headers=headers,
            allow_redirects=True,
            timeout=aiohttp.ClientTimeout(total=6),
        ) as hresp:
            if hresp.status in (200, 206):
                ctype = (hresp.headers.get("Content-Type") or "").lower()
                if "mpegurl" in ctype or "text/html" in ctype:
                    return None, False, None, f"Direct stream rejected (Content-Type: {ctype})"
                content_length = int(hresp.headers.get("Content-Length") or 0)
                accept_ranges = "bytes" in (hresp.headers.get("Accept-Ranges") or "").lower()
                if content_length > dl_limit:
                    return None, True, content_length / (1024 * 1024), ""
    except Exception:
        pass

    if accept_ranges and 2 * 1024 * 1024 < content_length <= dl_limit:
        num_parts = 4
        part_size = content_length // num_parts
        ranges = []
        for idx in range(num_parts):
            start_b = idx * part_size
            end_b = (content_length - 1) if idx == num_parts - 1 else (start_b + part_size - 1)
            ranges.append((idx, start_b, end_b))

        received_state = {"bytes": 0}
        lock = asyncio.Lock()

        async def _fetch_part(idx: int, start_b: int, end_b: int):
            p_hdrs = dict(headers)
            p_hdrs["Range"] = f"bytes={start_b}-{end_b}"
            async with session.get(
                url,
                headers=p_hdrs,
                timeout=aiohttp.ClientTimeout(total=60),
            ) as r:
                if r.status != 206:
                    return None
                buf = bytearray()
                async for chunk in r.content.iter_chunked(131072):
                    buf.extend(chunk)
                    async with lock:
                        received_state["bytes"] += len(chunk)
                        tot_rec = received_state["bytes"]
                    if progress_cb is not None:
                        pct = 65.0 + (tot_rec / content_length) * 25.0
                        cur_mb = tot_rec / (1024 * 1024)
                        tot_mb = content_length / (1024 * 1024)
                        el = max(time.time() - dl_start, 0.1)
                        spd = cur_mb / el
                        await progress_cb(f"Synva API • Downloading ({cur_mb:.1f} / {tot_mb:.1f} MB)...", pct, f"{spd:.1f} MB/s")
                return bytes(buf)

        try:
            parts = await asyncio.gather(*(_fetch_part(i, s, e) for i, s, e in ranges))
            if all(p is not None for p in parts):
                combined = b"".join(parts)
                if len(combined) == content_length:
                    return combined, False, None, ""
        except Exception:
            pass

    try:
        chunks = []
        received_bytes = 0
        async with session.get(
            url,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=65),
        ) as video_resp:
            if video_resp.status in (200, 206):
                ctype = (video_resp.headers.get("Content-Type") or "").lower()
                if "mpegurl" in ctype or "text/html" in ctype:
                    return None, False, None, f"Direct stream rejected (Content-Type: {ctype})"
                clen = int(video_resp.headers.get("Content-Length") or 0)
                if clen > dl_limit:
                    return None, True, clen / (1024 * 1024), ""
                async for chunk in video_resp.content.iter_chunked(262144):
                    received_bytes += len(chunk)
                    if received_bytes > dl_limit:
                        return None, True, (clen or received_bytes) / (1024 * 1024), ""
                    chunks.append(chunk)
                    if clen > 0 and progress_cb is not None:
                        dl_percent = 65.0 + (received_bytes / clen) * 25.0
                        cur_mb = received_bytes / (1024 * 1024)
                        tot_mb = clen / (1024 * 1024)
                        dl_elapsed = max(time.time() - dl_start, 0.1)
                        speed_mb = cur_mb / dl_elapsed
                        await progress_cb(
                            f"Synva API • Downloading ({cur_mb:.1f} / {tot_mb:.1f} MB)...",
                            dl_percent,
                            f"{speed_mb:.1f} MB/s",
                        )
                if chunks:
                    return b"".join(chunks), False, None, ""
                return None, False, None, "Empty media stream received"
            return None, False, None, f"Stream HTTP {video_resp.status}"
    except Exception as exc:
        return None, False, None, f"Stream error: {_clean_err(exc, 100)}"


def _classify_error(errors: list) -> tuple:
    joined = " ".join(errors).lower()
    if "synva_api" in joined and "not configured" in joined:
        return (
            "Server Problem",
            "Server API token (synva_api) is missing or not configured.",
            errors[-1] if errors else "Missing synva_api configuration",
        )
    if "ffmpeg" in joined:
        return (
            "Server Problem",
            "FFmpeg media processor is missing on the server.",
            errors[-1] if errors else "FFmpeg binary not found",
        )
    if "exceeds" in joined or "too large" in joined or "limit" in joined:
        return (
            "Link Problem",
            f"The video file is larger than Telegram's {config.MAX_UPLOAD_MB} MB bot upload limit.",
            errors[-1] if errors else f"File exceeds {config.MAX_UPLOAD_MB} MB limit",
        )
    if any(k in joined for k in ("private", "deleted", "unavailable", "not found", "404", "does not exist", "shortcode not found", "no media", "no video")):
        return (
            "Link Problem",
            "This post is private, deleted, expired, or does not contain a downloadable video.",
            errors[-1] if errors else "Post unavailable or has no video",
        )
    if any(k in joined for k in ("age", "restricted", "login", "sign in", "embed disabled", "confirm you're not a bot")):
        return (
            "Link Problem",
            "This video requires account login, age verification, or is restricted by the creator.",
            errors[-1] if errors else "Login or age restriction on link",
        )
    if any(k in joined for k in ("429", "rate limit", "ip/login blocked", "403", "blocked", "captcha")):
        return (
            "Server Problem",
            "The platform temporarily blocked or rate-limited the server IP. Please retry shortly.",
            errors[-1] if errors else "Platform rate limit / IP block",
        )
    if any(k in joined for k in ("timeout", "timed-out", "http 5", "connection", "ssl", "telegram upload failed", "synva api", "apify")):
        return (
            "Server Problem",
            "Temporary server or network error while fetching or uploading this video. Please try again.",
            errors[-1] if errors else "Upstream server or network timeout",
        )
    if any(k in joined for k in ("invalid", "unsupported", "unsafe")):
        return (
            "Link Problem",
            "The link appears invalid or is not supported.",
            errors[-1] if errors else "Invalid media link",
        )
    return (
        "Link Problem",
        "Could not extract a downloadable video from this link. Make sure the post is public and valid.",
        errors[-1] if errors else "No downloadable media stream found",
    )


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

    meta_block = ""
    clean_auth = _clean_author(author)
    if title or clean_auth or (duration and duration != "N/A"):
        m_lines = []
        if title:
            m_lines.append(f"├─ 📌 <b>Title:</b> <code>{html.escape(title[:80])}</code>")
        if clean_auth:
            m_lines.append(f"├─ 👤 <b>Creator:</b> <code>{html.escape(clean_auth[:50])}</code>")
        if duration and duration != "N/A":
            m_lines.append(f"└─ ⏱️ <b>Duration:</b> <code>{html.escape(duration)}</code>")
        meta_block = "<blockquote>" + "\n".join(m_lines) + "</blockquote>\n"

    issue_type, reason, detail = _classify_error(errors)
    issue_icon = "🖥️" if issue_type == "Server Problem" else "🔗"

    return (
        f"<blockquote>❌ <b>{p_name} Download Failed</b></blockquote>\n"
        + meta_block
        + f"<blockquote>{issue_icon} <b>Issue Type:</b> <code>{issue_type}</code>\n"
        + f"💡 <b>Reason:</b> {html.escape(reason)}\n"
        + f"📝 <b>Details:</b> <code>{html.escape(_clean_err(detail, 170))}</code></blockquote>"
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
    video_title = (yt_meta.get("title") or "Social Media Video").strip()
    author_name = _clean_author(yt_meta.get("channel"))
    duration_text = _format_exact_duration(yt_meta.get("duration")) if yt_meta.get("duration") else "N/A"

    try:
        url_matches = re.findall(r"https?://[^\s]+", text)
        target_url = next((u for u in url_matches if "tiktoklite" not in u), None) or (
            url_matches[0] if url_matches else text.strip()
        )
        if not await asyncio.to_thread(is_safe_public_url, target_url):
            await send_message(
                chat_id,
                _format_diagnostic_error("generic", target_url, ["Invalid, private, or unsafe URL detected."]),
                parse_mode="HTML",
                reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
                reply_to_message_id=msg_id,
            )
            return

        platform = _detect_platform(target_url)
        if platform == "tiktok" and "?" in target_url:
            target_url = target_url.split("?", 1)[0]

        await update_status(
            yt_meta.get("title", f"{config.BOT_NAME} • Synva API")[:45],
            f"Synva API • Resolving {platform.title()} media...",
            12,
            force=True,
        )
        await send_chat_action(chat_id, chat_action_name)

        multi_bundle = None
        yt_direct_bytes = None
        yt_direct_ext = ""

        if platform == "youtube":
            meta_task = asyncio.create_task(_fetch_youtube_meta(session, target_url))
            yt_cookie = _get_cookie_file("youtube")
            if yt_cookie and os.path.exists(yt_cookie):
                await update_status(video_title[:45], "Synva API • Fetching fast stream...", 28, force=True)
                yt_direct_bytes, dl_info, dl_ext, dl_err = await asyncio.to_thread(_download_ytdlp_file, target_url, audio_only)
                if dl_info:
                    if dl_info.get("title"):
                        video_title = dl_info["title"].strip()
                    author_name = _clean_author(dl_info.get("uploader") or dl_info.get("channel"), author_name)
                    if dl_info.get("duration"):
                        duration_text = _format_exact_duration(dl_info.get("duration"))
                if dl_ext:
                    yt_direct_ext = dl_ext
                if dl_err:
                    error_trace.append(dl_err)

            if yt_direct_bytes is None:
                async def _yt_prog(step: str, pct: float):
                    await update_status(video_title[:45], step, pct)

                multi_bundle, err = await _fetch_youtube_apify_api(
                    session,
                    target_url,
                    audio_only=audio_only,
                    progress_cb=_yt_prog,
                )
                if err:
                    error_trace.append(err)
                    multi_bundle, c_err = await _fetch_cobalt_api(session, target_url, audio_only=audio_only)
                    if c_err and _get_cobalt_instances():
                        error_trace.append(c_err)

            ymeta = await meta_task
            if ymeta:
                if ymeta.get("title") and video_title == "Social Media Video":
                    video_title = ymeta["title"]
                if ymeta.get("author") and not author_name:
                    author_name = ymeta["author"]
                if ymeta.get("duration") and ymeta["duration"] != "N/A" and duration_text == "N/A":
                    duration_text = ymeta["duration"]

        elif platform == "tiktok":
            multi_bundle, err = await _fetch_tiktok_api(session, target_url, audio_only=audio_only)
            if err:
                error_trace.append(err)

        elif platform == "instagram":
            multi_bundle, err = await _fetch_instagram_direct_api(session, target_url, audio_only=False)
            if err:
                error_trace.append(err)

        elif platform == "twitter":
            multi_bundle, err = await _fetch_twitter_api(session, target_url)
            if err:
                error_trace.append(err)
                multi_bundle, c_err = await _fetch_cobalt_api(session, target_url, audio_only=audio_only)
                if c_err and _get_cobalt_instances():
                    error_trace.append(c_err)

        elif platform == "facebook":
            multi_bundle, err = await _fetch_facebook_direct_api(session, target_url)
            if err:
                error_trace.append(err)

        elif platform == "reddit":
            multi_bundle, err = await _fetch_reddit_direct_api(session, target_url)
            if err:
                error_trace.append(err)

        elif platform == "pinterest":
            multi_bundle, err = await _fetch_pinterest_direct_api(session, target_url)
            if err:
                error_trace.append(err)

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
            album_author = _clean_author(multi_bundle.get("author")) or _clean_author(_extract_handle_from_url(target_url, platform)) or platform.title()
            await update_status(
                album_title[:40],
                f"Synva API • Fetching {len(items)} album items...",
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
                    f"Synva API • Uploading {len(valid_downloaded)} items...",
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
        reddit_audio_url = ""
        if multi_bundle:
            if multi_bundle.get("title"):
                video_title = multi_bundle["title"].strip()
            if multi_bundle.get("author"):
                author_name = _clean_author(multi_bundle["author"], author_name)
            if multi_bundle.get("duration") and multi_bundle.get("duration") != "N/A":
                duration_text = _format_exact_duration(multi_bundle["duration"])
            if multi_bundle.get("audio_url"):
                reddit_audio_url = multi_bundle["audio_url"]
        quality_label = "MP3 Audio" if audio_only else ((multi_bundle.get("quality") or "HD Video") if multi_bundle else "HD Video")
        music_url = multi_bundle.get("music", "") if multi_bundle else ""
        extra_qualities = []
        stream_headers = {"User-Agent": DEFAULT_UA}

        if multi_bundle and multi_bundle.get("items"):
            video_download_url = multi_bundle["items"][0].get("url", "")
            fallback_direct_url = video_download_url

        if yt_direct_bytes is None and (not video_download_url or not author_name or duration_text == "N/A") and not (platform == "youtube" and video_download_url):
            if not video_download_url:
                await update_status(video_title[:45], "Synva API • Extracting media stream...", 28, force=True)
            info, ytdlp_info_err = await asyncio.to_thread(_extract_ytdlp_info, target_url, audio_only)
            if info:
                if info.get("entries"):
                    info = info["entries"][0]
                if info.get("title") and (not video_download_url or video_title in ("Social Media Video", "Instagram Video", "Facebook Video", "Pinterest Video")):
                    video_title = info["title"].strip()
                author_name = _clean_author(
                    author_name or info.get("uploader") or info.get("channel") or info.get("creator") or info.get("uploader_id")
                )
                if duration_text == "N/A" and info.get("duration"):
                    duration_text = _format_exact_duration(info.get("duration"))
                if not video_download_url:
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
            elif not video_download_url:
                error_trace.append(ytdlp_info_err)

        media_bytes = yt_direct_bytes
        media_ext = yt_direct_ext or ("mp3" if audio_only else "mp4")
        oversized = False
        known_mb = None

        if media_bytes is None and platform == "reddit" and video_download_url and reddit_audio_url and not audio_only and _has_ffmpeg():
            await update_status(video_title[:45], "Synva API • Downloading & merging stream...", 58, force=True)
            merged = await asyncio.to_thread(_merge_av_urls_ffmpeg, video_download_url, reddit_audio_url)
            if merged:
                media_bytes = merged
                media_ext = "mp4"

        if media_bytes is None and video_download_url and await asyncio.to_thread(is_safe_public_url, video_download_url):
            await update_status(video_title[:45], "Synva API • Downloading stream...", 65, force=True)
            await send_chat_action(chat_id, chat_action_name)
            use_conv_limit = audio_only and _has_ffmpeg()
            dl_limit = 150 * 1024 * 1024 if use_conv_limit else config.MAX_UPLOAD_BYTES

            async def _dl_prog(step_s: str, pct: float, spd_s: str):
                await update_status(video_title[:45], step_s, pct, spd_s)

            dl_bytes, is_over, over_mb, dl_err = await _fast_download_url(
                session,
                video_download_url,
                stream_headers,
                dl_limit,
                progress_cb=_dl_prog,
            )
            if dl_bytes:
                media_bytes = dl_bytes
            if is_over:
                oversized = True
                known_mb = over_mb
            if dl_err:
                error_trace.append(dl_err)

        if media_bytes and not audio_only:
            probe_res = await asyncio.to_thread(_probe_media_bytes, media_bytes, media_ext)
            if probe_res["duration"] != "N/A":
                duration_text = probe_res["duration"]
            if probe_res["has_audio"] is False and platform != "youtube":
                await update_status(video_title[:45], "Synva API • Fetching stream with audio...", 72, force=True)
                yt_bytes, dl_info, dl_ext, dl_err = await asyncio.to_thread(_download_ytdlp_file, target_url, False)
                if yt_bytes:
                    yt_probe = await asyncio.to_thread(_probe_media_bytes, yt_bytes, dl_ext or "mp4")
                    if yt_probe["has_audio"] is not False:
                        media_bytes = yt_bytes
                        media_ext = dl_ext or "mp4"
                        probe_res = yt_probe
                        if dl_info:
                            if dl_info.get("title"):
                                video_title = dl_info["title"].strip()
                            author_name = _clean_author(dl_info.get("uploader") or dl_info.get("channel") or dl_info.get("creator"), author_name)
                        if probe_res["duration"] != "N/A":
                            duration_text = probe_res["duration"]
                elif dl_err:
                    error_trace.append(dl_err)
            media_bytes, media_ext = await asyncio.to_thread(_fix_mp4_audio_if_needed, media_bytes, probe_res, media_ext)

        if media_bytes is None and not oversized:
            await update_status(video_title[:45], "Synva API • Downloading & merging stream...", 62, force=True)
            await send_chat_action(chat_id, chat_action_name)
            media_bytes, dl_info, dl_ext, dl_err = await asyncio.to_thread(_download_ytdlp_file, target_url, audio_only)
            if dl_ext:
                media_ext = dl_ext
            if dl_info:
                video_title = (dl_info.get("title") or video_title).strip()
                author_name = _clean_author(
                    dl_info.get("uploader") or dl_info.get("channel") or dl_info.get("creator") or dl_info.get("uploader_id"),
                    author_name,
                )
                if duration_text == "N/A" and dl_info.get("duration"):
                    duration_text = _format_exact_duration(dl_info.get("duration"))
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
                error_trace.append(dl_err)
            if media_bytes and not audio_only:
                probe_res = await asyncio.to_thread(_probe_media_bytes, media_bytes, media_ext)
                if probe_res["duration"] != "N/A":
                    duration_text = probe_res["duration"]
                media_bytes, media_ext = await asyncio.to_thread(_fix_mp4_audio_if_needed, media_bytes, probe_res, media_ext)

        if media_bytes and audio_only:
            probe_aud = await asyncio.to_thread(_probe_media_bytes, media_bytes, media_ext)
            if probe_aud["duration"] != "N/A":
                duration_text = probe_aud["duration"]
            if media_ext != "mp3":
                await update_status(video_title[:45], "Synva API • Converting to MP3 audio...", 90, force=True)
                media_bytes, media_ext = await asyncio.to_thread(_convert_bytes_to_mp3, media_bytes)
                if len(media_bytes) > config.MAX_UPLOAD_BYTES:
                    known_mb = len(media_bytes) / (1024 * 1024)
                    oversized = True
                    media_bytes = None

        if not author_name:
            author_name = _clean_author(_extract_handle_from_url(target_url, platform)) or platform.title()

        def build_caption(size_label: str) -> str:
            head_icon = "🎵" if audio_only else "🎬"
            return (
                f"<blockquote>{head_icon} <b>{html.escape(video_title[:160])}</b></blockquote>\n"
                f"<blockquote>┌─ 👤 <b>Creator:</b> <code>{html.escape(author_name)}</code>\n"
                f"├─ ⏱️ <b>Duration:</b> <code>{html.escape(duration_text)}</code>\n"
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
                    author=author_name,
                    duration=duration_text,
                ),
                parse_mode="HTML",
                reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
                reply_to_message_id=msg_id,
            )
            return

        size_in_mb = len(media_bytes) / (1024 * 1024)
        await update_status(video_title[:45], "Synva API • Uploading to Telegram...", 100, force=True)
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
                    author=author_name,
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
        error_trace.append(f"Unexpected server error: {_clean_err(exc)}")
        await send_message(
            chat_id,
            _format_diagnostic_error(
                platform,
                target_url,
                error_trace,
                title=video_title if video_title != "Social Media Video" else "",
                author=author_name,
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
