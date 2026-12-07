import asyncio
import glob
import html
import json
import logging
import os
import re
import secrets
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
    "https://invidious.nerdvpn.de",
    "https://yt.chocolatemoo53.com",
    "https://invidious.tiekoetter.com",
    "https://inv.nadeko.net",
)


def is_supported_social_url(text: str) -> bool:
    low = text.lower()
    if "tiktok.com" in low or "vm.tiktok.com" in low:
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


def _get_cookie_file() -> str:
    if not config.YT_COOKIES:
        return ""
    cookie_path = "/tmp/synva_yt_cookies.txt"
    try:
        with open(cookie_path, "w", encoding="utf-8") as f:
            f.write(config.YT_COOKIES)
        return cookie_path
    except Exception:
        return ""


def _extract_youtube_id(url: str) -> str:
    m = re.search(r"(?:v=|\/|youtu\.be\/|embed\/|shorts\/)([0-9A-Za-z_-]{11})", url)
    return m.group(1) if m else ""


def _extract_instagram_shortcode(url: str) -> str:
    m = re.search(r"instagram\.com/(?:reel|p|tv)/([A-Za-z0-9_-]+)", url)
    return m.group(1) if m else ""


def _build_ydl_opts(fmt: str, flat: bool = False, outtmpl: str = None) -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": outtmpl is None,
        "format": fmt,
        "geo_bypass": True,
        "nocheckcertificate": True,
        "extractor_args": {
            "youtube": {
                "player_client": ["web_safari", "ios", "mweb", "tv_embedded"],
                "skip": ["hls", "dash"],
            }
        },
    }
    if outtmpl is not None:
        opts["outtmpl"] = outtmpl
        opts["max_filesize"] = config.MAX_UPLOAD_BYTES
    if flat:
        opts["extract_flat"] = True
    cookie_file = _get_cookie_file()
    if cookie_file and os.path.exists(cookie_file):
        opts["cookiefile"] = cookie_file
    return opts


def _extract_ytdlp_info(url: str, audio_only: bool = False) -> dict:
    if audio_only:
        fmt = "bestaudio[ext=m4a][protocol^=http]/bestaudio[protocol^=http]/bestaudio/best"
    else:
        fmt = (
            "best[ext=mp4][vcodec!=none][acodec!=none][filesize<45M]/"
            "18/"
            "best[ext=mp4][vcodec!=none][acodec!=none]/"
            "best[vcodec!=none][acodec!=none]/"
            "best"
        )
    with yt_dlp.YoutubeDL(_build_ydl_opts(fmt)) as ydl:
        return ydl.extract_info(url, download=False)


def _download_ytdlp_file(url: str, audio_only: bool = False) -> tuple:
    uid = uuid.uuid4().hex[:10]
    outtmpl = f"/tmp/sv_{uid}.%(ext)s"
    if audio_only:
        fmt = "bestaudio[ext=m4a][filesize<45M]/bestaudio[filesize<45M]/bestaudio[ext=m4a]/bestaudio/18"
    else:
        fmt = (
            "best[ext=mp4][vcodec!=none][acodec!=none][filesize<45M]/"
            "18/"
            "best[ext=mp4][vcodec!=none][acodec!=none]/"
            "best[vcodec!=none][acodec!=none]"
        )
    try:
        with yt_dlp.YoutubeDL(_build_ydl_opts(fmt, outtmpl=outtmpl)) as ydl:
            info = ydl.extract_info(url, download=True)
        files = glob.glob(f"/tmp/sv_{uid}.*")
        if not files:
            return None, info
        filepath = files[0]
        if os.path.getsize(filepath) > config.MAX_UPLOAD_BYTES:
            os.remove(filepath)
            return None, info
        with open(filepath, "rb") as f:
            data = f.read()
        os.remove(filepath)
        return data, info
    except Exception:
        for leftover in glob.glob(f"/tmp/sv_{uid}.*"):
            try:
                os.remove(leftover)
            except Exception:
                pass
        return None, None


def _ytdlp_search_sync(query: str, limit: int = 5) -> list:
    opts = _build_ydl_opts("best", flat=True)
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
            async with session.get(search_url) as resp:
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
                        async with session.get(details_url) as dresp:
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
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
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
    if raw_url and ".m3u8" not in raw_url.lower():
        h = info.get("height")
        return raw_url, (f"{h}p" if h else "HD Video"), info.get("http_headers") or {}
    return "", "", {}


async def _fetch_instagram_direct_api(session: aiohttp.ClientSession, url: str) -> dict:
    shortcode = _extract_instagram_shortcode(url)
    if not shortcode:
        return None

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "X-IG-App-ID": "936619743392459",
        "X-FB-LSD": "AVqbxe3J_YA",
        "X-ASBD-ID": "129477",
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "*/*",
    }
    gql_data = {
        "lsd": "AVqbxe3J_YA",
        "variables": json.dumps({"shortcode": shortcode}),
        "doc_id": "10015901848480474",
    }

    try:
        async with session.post(
            "https://www.instagram.com/api/graphql",
            data=gql_data,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=8),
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
                        caption_node = (media.get("edge_media_to_caption") or {}).get("edges") or []
                        caption_text = caption_node[0].get("node", {}).get("text", "") if caption_node else "Instagram Post"
                        return {
                            "title": caption_text.strip()[:100] or "Instagram Media",
                            "author": author,
                            "items": items,
                        }
    except Exception:
        pass

    fixers = (
        f"https://www.instagramez.com/reel/{shortcode}",
        f"https://ddinstagram.com/reel/{shortcode}",
        f"https://ddinstagram.com/p/{shortcode}",
    )
    bot_hdrs = {"User-Agent": "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)"}

    for f_url in fixers:
        try:
            async with session.get(f_url, headers=bot_hdrs, timeout=aiohttp.ClientTimeout(total=7)) as resp:
                if resp.status == 200:
                    text_html = await resp.text()
                    v_match = re.search(r'<meta\s+property="og:video(?::secure_url)?"\s+content="([^"]+)"', text_html)
                    if not v_match:
                        v_match = re.search(r'<meta\s+name="twitter:player:stream"\s+content="([^"]+)"', text_html)
                    if v_match:
                        return {
                            "title": "Instagram Video",
                            "author": "Instagram Creator",
                            "items": [{"type": "video", "url": html.unescape(v_match.group(1))}],
                        }
                    img_match = re.search(r'<meta\s+property="og:image"\s+content="([^"]+)"', text_html)
                    if img_match:
                        return {
                            "title": "Instagram Photo",
                            "author": "Instagram Creator",
                            "items": [{"type": "photo", "url": html.unescape(img_match.group(1))}],
                        }
        except Exception:
            continue

    return None


async def _fetch_youtube_invidious_api(session: aiohttp.ClientSession, url: str, audio_only: bool = False) -> dict:
    vid_id = _extract_youtube_id(url)
    if not vid_id:
        return None

    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    for host in INVIDIOUS_HOSTS:
        try:
            api_url = f"{host}/api/v1/videos/{vid_id}"
            async with session.get(api_url, headers=headers, timeout=aiohttp.ClientTimeout(total=7)) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    title = data.get("title") or "YouTube Video"
                    author = data.get("author") or "YouTube Creator"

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
                                "items": [{"type": "audio", "url": best_a["url"]}],
                            }

                    formats = data.get("formatStreams") or []
                    if formats:
                        mp4_streams = [
                            s for s in formats
                            if s.get("url") and "mp4" in str(s.get("type", "")).lower()
                        ]
                        target_list = mp4_streams if mp4_streams else formats
                        best_v = sorted(target_list, key=lambda x: int(str(x.get("resolution", "0")).rstrip("p") or 0), reverse=True)[0]
                        return {
                            "title": title,
                            "author": author,
                            "items": [{"type": "video", "url": best_v["url"]}],
                        }
        except Exception:
            continue
    return None


async def _fetch_twitter_api(session: aiohttp.ClientSession, url: str) -> dict:
    try:
        parsed = urlparse(url)
        path = parsed.path.strip("/")
        endpoints = (
            f"https://api.fxtwitter.com/{path}",
            f"https://api.vxtwitter.com/{path}",
        )
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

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

                        for v in videos:
                            if v.get("url"):
                                items.append({"type": "video", "url": v["url"]})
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
                                "items": items,
                            }
            except Exception:
                continue
    except Exception:
        pass
    return None


async def handle_video_download(chat_id: int, msg: dict, text: str, audio_only: bool = False):
    session = get_session()
    msg_id = msg["message_id"]
    status_msg_id = None
    spin_index = 0
    spinner_frames = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
    start_ts = time.time()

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

    async def update_status(title: str, step_text: str, percent: float = None, speed_text: str = ""):
        nonlocal status_msg_id
        loader = next_loader()
        elapsed = f"{time.time() - start_ts:.1f}s"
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
        else:
            await edit_message_text(chat_id, status_msg_id, content, parse_mode="HTML")

    chat_action_name = "upload_voice" if audio_only else "upload_video"
    stop_action = asyncio.Event()
    action_task = asyncio.create_task(keep_chat_action(chat_id, chat_action_name, stop_action))

    try:
        url_matches = re.findall(r"https?://[^\s]+", text)
        target_url = next((u for u in url_matches if "tiktoklite" not in u), None) or (
            url_matches[0] if url_matches else text.strip()
        )
        if not await asyncio.to_thread(is_safe_public_url, target_url):
            await send_message(
                chat_id,
                "<blockquote>⚠️ <b>Invalid or blocked URL.</b> Please send a valid public social video link.</blockquote>",
                parse_mode="HTML",
                reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
                reply_to_message_id=msg_id,
            )
            return

        t_low = target_url.lower()
        is_tiktok = "tiktok.com" in t_low or "vm.tiktok.com" in t_low
        is_instagram = "instagram.com" in t_low or "instagr.am" in t_low
        is_twitter = "twitter.com" in t_low or "x.com" in t_low
        is_youtube = "youtube.com" in t_low or "youtu.be" in t_low

        if is_tiktok and "?" in target_url:
            target_url = target_url.split("?", 1)[0]

        await update_status(f"{config.BOT_NAME} • Media Engine", "Resolving media metadata...", 15)
        await send_chat_action(chat_id, chat_action_name)

        multi_bundle = None

        if is_tiktok:
            try:
                headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
                async with session.get(
                    f"https://www.tikwm.com/api/?url={quote(target_url, safe='')}",
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=8),
                ) as api_resp:
                    api_data = await api_resp.json(content_type=None)
                data = api_data.get("data") if api_data and api_data.get("code") == 0 else None
                if data:
                    author_info = data.get("author") or {}
                    author_name = author_info.get("nickname") or author_info.get("unique_id") or "TikTok Creator"
                    t_title = (data.get("title") or "TikTok Video").strip()
                    imgs = data.get("images") or []
                    if imgs and not audio_only:
                        multi_bundle = {
                            "title": t_title,
                            "author": author_name,
                            "items": [{"type": "photo", "url": u} for u in imgs],
                            "music": data.get("music") or "",
                        }
                    else:
                        v_u = (data.get("music") or "") if audio_only else (data.get("hdplay") or data.get("play") or "")
                        if v_u:
                            multi_bundle = {
                                "title": t_title,
                                "author": author_name,
                                "items": [{"type": "audio" if audio_only else "video", "url": v_u}],
                                "music": data.get("music") or "",
                            }
            except Exception:
                pass

        if not multi_bundle and is_instagram:
            multi_bundle = await _fetch_instagram_direct_api(session, target_url)

        if not multi_bundle and is_twitter:
            multi_bundle = await _fetch_twitter_api(session, target_url)

        if not multi_bundle and is_youtube:
            multi_bundle = await _fetch_youtube_invidious_api(session, target_url, audio_only=audio_only)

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
            await update_status(
                multi_bundle.get("title", "Media Album")[:40],
                f"Fetching {len(items)} media items in album...",
                50,
            )

            sem = asyncio.Semaphore(4)

            async def fetch_item(idx: int, it: dict):
                async with sem:
                    try:
                        async with session.get(
                            it["url"],
                            headers={"User-Agent": "Mozilla/5.0"},
                            timeout=aiohttp.ClientTimeout(total=20),
                        ) as r:
                            if r.status in (200, 206):
                                b = await r.read()
                                if len(b) <= config.MAX_UPLOAD_BYTES:
                                    return (idx, it["type"], b)
                    except Exception:
                        pass
                return (idx, it["type"], None)

            downloaded = await asyncio.gather(*(fetch_item(i, it) for i, it in enumerate(items)))
            valid_downloaded = [d for d in downloaded if d[2]]

            if valid_downloaded:
                await update_status(
                    multi_bundle.get("title", "Media Album")[:40],
                    f"Uploading {len(valid_downloaded)} media items...",
                    88,
                )

                album_caption = (
                    f"<blockquote>🖼️ <b>{html.escape(multi_bundle.get('title', 'Media Album')[:150])}</b></blockquote>\n"
                    f"<blockquote>┌─ 👤 <b>Creator:</b> <code>{html.escape(multi_bundle.get('author', 'Creator'))}</code>\n"
                    f"├─ 📦 <b>Items:</b> <code>{len(valid_downloaded)}</code>\n"
                    f"└─ 📥 <b>By:</b> {buyer_html}</blockquote>"
                )

                form = aiohttp.FormData()
                form.add_field("chat_id", str(chat_id))
                form.add_field("reply_parameters", json.dumps(reply_params(msg_id)))

                media_entries = []
                for idx, m_type, m_bytes in valid_downloaded:
                    ext = "mp4" if m_type == "video" else "jpg"
                    field_name = f"file_{idx}"
                    form.add_field(field_name, m_bytes, filename=f"item_{idx}.{ext}")
                    entry = {"type": m_type, "media": f"attach://{field_name}"}
                    if idx == 0:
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

        video_download_url = ""
        video_title = multi_bundle.get("title", "Social Media Video") if multi_bundle else "Social Media Video"
        author_name = multi_bundle.get("author", "Creator") if multi_bundle else "Creator"
        duration_text = "N/A"
        quality_label = "MP3 Audio" if audio_only else "HD Video"
        music_url = multi_bundle.get("music", "") if multi_bundle else ""
        extra_qualities = []
        stream_headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

        if multi_bundle and multi_bundle.get("items"):
            first_item = multi_bundle["items"][0]
            video_download_url = first_item.get("url", "")

        if not video_download_url:
            info = await asyncio.to_thread(_extract_ytdlp_info, target_url, audio_only)
            if info:
                if info.get("entries"):
                    info = info["entries"][0]
                video_title = (info.get("title") or "Social Media Video").strip()
                author_name = info.get("uploader") or info.get("channel") or "Creator"
                duration_text = format_duration(info.get("duration"))
                picked_url, picked_q, picked_headers = _pick_direct_http_format(info, audio_only=audio_only)
                video_download_url = picked_url
                if picked_q:
                    quality_label = picked_q
                if picked_headers:
                    stream_headers.update(picked_headers)
                elif info.get("http_headers"):
                    stream_headers.update(info["http_headers"])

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

        if not video_download_url:
            if status_msg_id:
                await delete_message(chat_id, status_msg_id)
            await send_message(
                chat_id,
                (
                    f"<blockquote>⚠️ <b>Could not extract stream.</b></blockquote>\n"
                    f"<blockquote>🔗 Open directly via the original link below:</blockquote>"
                ),
                parse_mode="HTML",
                reply_markup={
                    "inline_keyboard": [
                        [{"text": "🔗 Open Original", "url": target_url, "style": "primary"}],
                        [config.CLOSE_BUTTON],
                    ]
                },
                reply_to_message_id=msg_id,
            )
            return

        def build_caption(size_label: str) -> str:
            head_icon = "🎵" if audio_only else "🎬"
            return (
                f"<blockquote>{head_icon} <b>{html.escape(video_title[:160])}</b></blockquote>\n"
                f"<blockquote>┌─ 👤 <b>Creator:</b> <code>{html.escape(author_name)}</code>\n"
                f"├─ ⏱️ <b>Duration:</b> <code>{duration_text}</code>\n"
                f"├─ 🎞️ <b>Quality:</b> <code>{html.escape(quality_label)}</code>\n"
                f"├─ 📦 <b>Size:</b> <code>{size_label}</code>\n"
                f"└─ 📥 <b>By:</b> {buyer_html}</blockquote>"
            )

        await update_status(video_title[:45], "Downloading media stream...", 45)
        await send_chat_action(chat_id, chat_action_name)

        media_bytes = None
        oversized = False
        known_mb = None

        if await asyncio.to_thread(is_safe_public_url, video_download_url):
            try:
                dl_start = time.time()
                chunks = []
                received_bytes = 0
                async with session.get(video_download_url, headers=stream_headers, timeout=aiohttp.ClientTimeout(total=55)) as video_resp:
                    if video_resp.status in (200, 206):
                        ctype = (video_resp.headers.get("Content-Type") or "").lower()
                        if "mpegurl" not in ctype and "text/html" not in ctype:
                            content_length = int(video_resp.headers.get("Content-Length") or 0)
                            if content_length > config.MAX_UPLOAD_BYTES:
                                oversized = True
                                known_mb = content_length / (1024 * 1024)
                            else:
                                last_reported = 45.0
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
                                        if dl_percent - last_reported >= 8.0:
                                            last_reported = dl_percent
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
                                            await send_chat_action(chat_id, chat_action_name)
                                if not oversized and chunks:
                                    media_bytes = b"".join(chunks)
            except Exception:
                media_bytes = None

        if media_bytes is None and not oversized:
            await update_status(video_title[:45], "Fetching via secondary engine...", 70)
            media_bytes, dl_info = await asyncio.to_thread(_download_ytdlp_file, target_url, audio_only)
            if media_bytes is None and dl_info:
                fsize = dl_info.get("filesize") or dl_info.get("filesize_approx") or 0
                if fsize > config.MAX_UPLOAD_BYTES:
                    oversized = True
                    known_mb = fsize / (1024 * 1024)

        if oversized:
            if status_msg_id:
                await delete_message(chat_id, status_msg_id)
            size_label = f"{known_mb:.1f} MB" if known_mb else f">{config.MAX_UPLOAD_MB} MB"
            buttons = [[{"text": f"📥 {quality_label} ({size_label})", "url": video_download_url, "style": "success"}]]
            seen_h = set()
            for h, u in sorted(extra_qualities, key=lambda x: x[0], reverse=True):
                if h not in seen_h and u != video_download_url and len(buttons) < 4:
                    seen_h.add(h)
                    buttons.append([{"text": f"📥 Download {h}p", "url": u, "style": "primary"}])
            if music_url and not audio_only:
                buttons.append([{"text": "🎵 Download Audio", "url": music_url, "style": "primary"}])
            buttons.append([config.CLOSE_BUTTON])
            await send_message(
                chat_id,
                build_caption(size_label)
                + f"\n<blockquote>⚠️ <b>File exceeds {config.MAX_UPLOAD_MB}MB chat limit!</b> Use direct buttons:</blockquote>",
                parse_mode="HTML",
                reply_markup={"inline_keyboard": buttons},
                reply_to_message_id=msg_id,
            )
            config.bot_stats["tiktok_downloads"] += 1
            return

        if not media_bytes:
            if status_msg_id:
                await delete_message(chat_id, status_msg_id)
            buttons = []
            if video_download_url:
                buttons.append([{"text": "📥 Direct Stream", "url": video_download_url, "style": "success"}],)
            buttons.append([{"text": "🔗 Original Link", "url": target_url, "style": "primary"}])
            buttons.append([config.CLOSE_BUTTON])
            await send_message(
                chat_id,
                build_caption("External Stream")
                + "\n<blockquote>⚠️ <b>Direct upload restricted.</b> Use link buttons below:</blockquote>",
                parse_mode="HTML",
                reply_markup={"inline_keyboard": buttons},
                reply_to_message_id=msg_id,
            )
            return

        size_in_mb = len(media_bytes) / (1024 * 1024)

        await update_status(video_title[:45], "Uploading to Telegram...", 100)
        await asyncio.sleep(0.25)
        await send_chat_action(chat_id, chat_action_name)

        buttons = [[{"text": "🔗 Original Link", "url": target_url, "style": "primary"}]]
        if music_url and not audio_only:
            buttons.append([{"text": "🎵 Download Audio", "url": music_url, "style": "success"}])
        buttons.append([config.CLOSE_BUTTON])

        form = aiohttp.FormData()
        form.add_field("chat_id", str(chat_id))
        if audio_only:
            form.add_field("audio", media_bytes, filename="synva_audio.mp3", content_type="audio/mpeg")
            form.add_field("title", video_title[:64])
            form.add_field("performer", author_name[:64])
        else:
            form.add_field("video", media_bytes, filename="synva_video.mp4", content_type="video/mp4")
            form.add_field("supports_streaming", "true")
        form.add_field("caption", build_caption(f"{size_in_mb:.2f} MB"))
        form.add_field("parse_mode", "HTML")
        form.add_field("reply_parameters", json.dumps(reply_params(msg_id)))
        form.add_field("reply_markup", json.dumps({"inline_keyboard": buttons}))

        await tg_api("sendAudio" if audio_only else "sendVideo", form_data=form)
        config.bot_stats["tiktok_downloads"] += 1

        if status_msg_id:
            await delete_message(chat_id, status_msg_id)

    except Exception as exc:
        logger.warning("Media download error: %s", redact_secret(str(exc)))
        if status_msg_id:
            await delete_message(chat_id, status_msg_id)
        await send_message(
            chat_id,
            "<blockquote>⚠️ <b>Unable to download this link right now.</b>\n\n🔗 <b>Please check that the link is public and try again.</b> ✅</blockquote>",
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
        fake_msg = {"message_id": msg_id, "from": user}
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
