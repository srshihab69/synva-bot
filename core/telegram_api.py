import asyncio
import html
import json
import logging
import math

import aiohttp

from core import config

logger = logging.getLogger("synva")

_session_holder = {"session": None}


async def init_session():
    if _session_holder["session"] is None or _session_holder["session"].closed:
        timeout = aiohttp.ClientTimeout(total=120)
        _session_holder["session"] = aiohttp.ClientSession(timeout=timeout)


async def close_session():
    session = _session_holder["session"]
    if session is not None and not session.closed:
        await session.close()
    _session_holder["session"] = None


def get_session() -> aiohttp.ClientSession:
    return _session_holder["session"]


def tg_url(method: str) -> str:
    return f"https://api.telegram.org/bot{config.BOT_TOKEN}/{method}"


def tg_file_url(file_path: str) -> str:
    return f"https://api.telegram.org/file/bot{config.BOT_TOKEN}/{file_path.lstrip('/')}"


def format_size(num_bytes) -> str:
    if not num_bytes:
        return "N/A"
    k = 1024
    sizes = ["Bytes", "KB", "MB", "GB"]
    i = min(int(math.floor(math.log(num_bytes) / math.log(k))), len(sizes) - 1)
    return f"{round(num_bytes / math.pow(k, i), 2)} {sizes[i]}"


def format_duration(sec) -> str:
    if sec is None:
        return "N/A"
    sec = int(sec)
    mins, rem_sec = divmod(sec, 60)
    hours, mins = divmod(mins, 60)
    if hours > 0:
        return f"{hours:02d}:{mins:02d}:{rem_sec:02d}"
    return f"{mins:02d}:{rem_sec:02d}"


def format_uptime(seconds: float) -> str:
    total = int(seconds)
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours:02d}h {mins:02d}m {secs:02d}s"
    return f"{hours:02d}h {mins:02d}m {secs:02d}s"


def reply_params(msg_id):
    if not msg_id:
        return None
    return {"message_id": msg_id, "allow_sending_without_reply": True}


def copy_button(label: str, text_value: str) -> dict:
    if not text_value or len(text_value) > 256:
        return None
    return {"text": label, "copy_text": {"text": text_value}, "style": "success"}


async def tg_api(method: str, payload: dict = None, form_data: aiohttp.FormData = None):
    session = get_session()
    if not config.BOT_TOKEN or session is None:
        return None
    try:
        if form_data is not None:
            async with session.post(tg_url(method), data=form_data) as resp:
                return await resp.json()
        async with session.post(tg_url(method), json=payload or {}) as resp:
            return await resp.json()
    except Exception as exc:
        logger.warning("tg_api %s error: %s", method, config.redact_secret(str(exc)))
        return None


async def download_tg_file_bytes(file_id: str, max_bytes: int = 20 * 1024 * 1024) -> bytes:
    session = get_session()
    if session is None or not file_id:
        return None
    res = await tg_api("getFile", {"file_id": file_id})
    if not res or not res.get("ok"):
        return None
    result = res["result"]
    file_size = result.get("file_size") or 0
    if file_size > max_bytes:
        return None
    file_path = result.get("file_path")
    if not file_path:
        return None
    try:
        async with session.get(tg_file_url(file_path)) as resp:
            if resp.status != 200:
                return None
            content_len = int(resp.headers.get("Content-Length") or 0)
            if content_len > max_bytes:
                return None
            chunks = []
            total = 0
            async for chunk in resp.content.iter_chunked(65536):
                total += len(chunk)
                if total > max_bytes:
                    return None
                chunks.append(chunk)
            return b"".join(chunks)
    except Exception as exc:
        logger.warning("download_tg_file_bytes error: %s", config.redact_secret(str(exc)))
    return None


async def send_chat_action(chat_id, action: str):
    await tg_api("sendChatAction", {"chat_id": chat_id, "action": action})


async def keep_chat_action(chat_id, action: str, stop_event: asyncio.Event):
    while not stop_event.is_set():
        await send_chat_action(chat_id, action)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=3.5)
        except asyncio.TimeoutError:
            continue


async def send_message(
    chat_id,
    text: str,
    parse_mode: str = "HTML",
    reply_markup: dict = None,
    reply_to_message_id: int = None,
    disable_preview: bool = False,
):
    payload = {
        "chat_id": chat_id,
        "text": text,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    if disable_preview:
        payload["link_preview_options"] = {"is_disabled": True}
    rp = reply_params(reply_to_message_id)
    if rp:
        payload["reply_parameters"] = rp
    return await tg_api("sendMessage", payload)


async def send_file_bytes(
    method: str,
    field: str,
    chat_id,
    data_bytes: bytes,
    filename: str,
    content_type: str,
    caption: str = "",
    reply_to_message_id: int = None,
    reply_markup: dict = None,
    thumbnail_bytes: bytes = None,
):
    form = aiohttp.FormData()
    form.add_field("chat_id", str(chat_id))
    form.add_field(field, data_bytes, filename=filename, content_type=content_type)
    if thumbnail_bytes:
        form.add_field("thumbnail", thumbnail_bytes, filename="thumb.jpg", content_type="image/jpeg")
    if caption:
        form.add_field("caption", caption)
        form.add_field("parse_mode", "HTML")
    if reply_to_message_id:
        form.add_field("reply_parameters", json.dumps(reply_params(reply_to_message_id)))
    if reply_markup:
        form.add_field("reply_markup", json.dumps(reply_markup))
    return await tg_api(method, form_data=form)


async def edit_message_text(
    chat_id,
    message_id: int,
    text: str,
    parse_mode: str = "HTML",
    reply_markup: dict = None,
    disable_preview: bool = False,
):
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    if disable_preview:
        payload["link_preview_options"] = {"is_disabled": True}
    return await tg_api("editMessageText", payload)


async def edit_message_reply_markup(chat_id, message_id: int, reply_markup: dict = None):
    if not chat_id or not message_id:
        return None
    return await tg_api(
        "editMessageReplyMarkup",
        {
            "chat_id": chat_id,
            "message_id": message_id,
            "reply_markup": reply_markup or {"inline_keyboard": []},
        },
    )


async def delete_message(chat_id, message_id: int):
    if not chat_id or not message_id:
        return None
    return await tg_api("deleteMessage", {"chat_id": chat_id, "message_id": message_id})


async def answer_callback_query(callback_query_id: str, text: str = "", show_alert: bool = False):
    return await tg_api(
        "answerCallbackQuery",
        {
            "callback_query_id": callback_query_id,
            "text": text,
            "show_alert": show_alert,
        },
    )


async def check_user_verification(user_id: int) -> bool:
    if not user_id:
        return False
    res = await tg_api("getChatMember", {"chat_id": config.VERIFY_CHANNEL, "user_id": user_id})
    if res and res.get("ok"):
        status = res.get("result", {}).get("status", "")
        return status in ("creator", "administrator", "member")
    return False


async def send_verification_message(chat_id: int, reply_to_message_id: int = None):
    await send_message(
        chat_id,
        (
            f"<blockquote>⚠️ <b>Channel Verification Required</b></blockquote>\n"
            f"<blockquote>Please join our official channel first to unlock <b>{config.BOT_NAME}</b>! 👇</blockquote>"
        ),
        parse_mode="HTML",
        reply_markup={
            "inline_keyboard": [
                [{"text": "📢 Join Channel", "url": "https://t.me/SRmodxPremium", "style": "primary"}],
                [{"text": "✅ Verify", "callback_data": "check_subscription", "style": "success"}],
            ]
        },
        reply_to_message_id=reply_to_message_id,
    )


async def handle_media_payload(chat_id: int, media_data: dict, reply_to_message_id: int = None) -> bool:
    if media_data and media_data.get("fileId"):
        user = media_data.get("user") or {}
        raw_name = user.get("first_name") or "Unknown User"
        generator_name = html.escape(raw_name)
        generator_id = user.get("id", "N/A")
        username = user.get("username")
        generator_username = f"@{html.escape(username)}" if username else "No Username"
        user_link_html = (
            f'<a href="https://t.me/{html.escape(username)}">{generator_name}</a>'
            if username
            else f"<code>{generator_name}</code>"
        )

        header_text = (
            f"<blockquote>👤 <b>Generated By:</b> {user_link_html}\n"
            f"🆔 ID: <code>{generator_id}</code>\n"
            f"🏷️ Username: {generator_username}</blockquote>\n"
        )

        file_type = media_data.get("fileType")
        file_id = media_data.get("fileId")
        rp = reply_params(reply_to_message_id)
        close_markup = {"inline_keyboard": [[config.CLOSE_BUTTON]]}

        action_map = {
            "photo": "upload_photo",
            "video": "upload_video",
            "gif": "upload_video",
            "document": "upload_document",
            "audio": "upload_voice",
            "voice": "upload_voice",
        }
        if file_type in action_map:
            await send_chat_action(chat_id, action_map[file_type])

        method_map = {
            "photo": ("sendPhoto", "photo", "✨ <b>Here is your requested photo!</b>"),
            "video": ("sendVideo", "video", "✨ <b>Here is your requested video!</b>"),
            "gif": ("sendAnimation", "animation", "✨ <b>Here is your requested GIF!</b>"),
            "document": ("sendDocument", "document", "✨ <b>Here is your requested document!</b>"),
            "audio": ("sendAudio", "audio", "✨ <b>Here is your requested audio!</b>"),
            "voice": ("sendVoice", "voice", "✨ <b>Here is your requested voice!</b>"),
        }

        if file_type in method_map:
            api_method, field_name, caption_suffix = method_map[file_type]
            payload = {
                "chat_id": chat_id,
                field_name: file_id,
                "caption": header_text + caption_suffix,
                "parse_mode": "HTML",
                "reply_markup": close_markup,
            }
            if rp:
                payload["reply_parameters"] = rp
            await tg_api(api_method, payload)
            return True

        if file_type == "sticker":
            payload = {"chat_id": chat_id, "sticker": file_id, "reply_markup": close_markup}
            if rp:
                payload["reply_parameters"] = rp
            await tg_api("sendSticker", payload)
            return True

    await send_message(
        chat_id,
        (
            f"<blockquote>❌ <b>Link Expired or Not Found</b></blockquote>\n"
            f"<blockquote>This media link has expired or is invalid. Please send the media to {config.BOT_NAME} again for a fresh link.</blockquote>"
        ),
        parse_mode="HTML",
        reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
        reply_to_message_id=reply_to_message_id,
    )
    return False
