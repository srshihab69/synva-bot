import asyncio
import html
import io
import secrets

from PIL import Image, ImageOps

from core import config, database, mode_manager
from core.telegram_api import (
    answer_callback_query,
    delete_message,
    download_tg_file_bytes,
    edit_message_text,
    format_size,
    send_chat_action,
    send_file_bytes,
    send_message,
)

img_sessions = {}
img_file_cache = {}


def _make_bar(pct: int, width: int = 10) -> str:
    filled = min(width, max(0, round((pct / 100) * width)))
    return f"[{'▓' * filled}{'░' * (width - filled)}]"


def _cache_image_ref(file_id: str, key: str = "") -> str:
    if key:
        return key
    if len(img_file_cache) > 500:
        img_file_cache.clear()
    token = f"img_{secrets.token_hex(4)}"
    img_file_cache[token] = file_id
    return token


async def _resolve_file_id(key: str) -> str:
    if not key:
        return ""
    if key in img_file_cache:
        return img_file_cache[key]
    media_item = await database.get_media(key)
    if media_item and media_item.get("fileId"):
        return media_item["fileId"]
    return ""


def _to_rgb_clean(img: Image.Image) -> Image.Image:
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[3])
        return bg
    if img.mode != "RGB":
        return img.convert("RGB")
    return img


def _save_jpeg_bytes(rgb: Image.Image, quality: int) -> bytes:
    buf = io.BytesIO()
    rgb.save(buf, format="JPEG", quality=quality, optimize=True)
    return buf.getvalue()


def _compress_to_target_kb_sync(raw_bytes: bytes, target_kb: int) -> bytes:
    target_bytes = max(10, int(target_kb)) * 1024
    rgb = _to_rgb_clean(Image.open(io.BytesIO(raw_bytes)))
    work = rgb.copy()

    for _ in range(8):
        low, high = 15, 95
        best_fit = None
        smallest = _save_jpeg_bytes(work, low)
        if len(smallest) <= target_bytes:
            best_fit = smallest
            while low <= high:
                mid = (low + high) // 2
                trial = _save_jpeg_bytes(work, mid)
                if len(trial) <= target_bytes:
                    best_fit = trial
                    low = mid + 1
                else:
                    high = mid - 1
            if best_fit:
                return best_fit

        w, h = work.size
        if max(w, h) <= 120:
            return smallest
        new_w = max(80, int(w * 0.80))
        new_h = max(80, int(h * 0.80))
        work = work.resize((new_w, new_h), Image.Resampling.LANCZOS)

    return _save_jpeg_bytes(work, 15)


def _convert_format_sync(raw_bytes: bytes, fmt: str) -> tuple:
    img = ImageOps.exif_transpose(Image.open(io.BytesIO(raw_bytes)))
    buf = io.BytesIO()
    f_low = fmt.lower()
    if f_low == "jpg":
        rgb = _to_rgb_clean(img)
        rgb.save(buf, format="JPEG", quality=94, optimize=True)
        return buf.getvalue(), "synva_image.jpg", "image/jpeg", "JPG"
    if f_low == "png":
        rgba = img.convert("RGBA")
        rgba.save(buf, format="PNG", optimize=True)
        return buf.getvalue(), "synva_image.png", "image/png", "PNG"
    rgba = img.convert("RGBA")
    rgba.save(buf, format="WEBP", quality=92)
    return buf.getvalue(), "synva_image.webp", "image/webp", "WebP"


def _studio_markup(key: str) -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "🗜️ 100 KB", "callback_data": f"img_kb:100:{key}", "style": "success"},
                {"text": "🗜️ 200 KB", "callback_data": f"img_kb:200:{key}", "style": "success"},
            ],
            [
                {"text": "🗜️ 300 KB", "callback_data": f"img_kb:300:{key}", "style": "primary"},
                {"text": "✏️ Custom KB", "callback_data": f"img_kb_ask:{key}", "style": "primary"},
            ],
            [
                {"text": "🖼️ PNG", "callback_data": f"img_fmt:png:{key}", "style": "primary"},
                {"text": "🖼️ JPG", "callback_data": f"img_fmt:jpg:{key}", "style": "primary"},
                {"text": "🖼️ WebP", "callback_data": f"img_fmt:webp:{key}", "style": "primary"},
            ],
            [
                {"text": "❌ Cancel", "callback_data": "img_cancel", "style": "danger"},
            ],
        ]
    }


async def _send_studio_menu(chat_id: int, msg_id: int, key: str, reply_to_message_id: int = None):
    text = (
        f"<blockquote>🖼️ <b>{config.BOT_NAME} • Image Studio</b></blockquote>\n"
        f"<blockquote>Choose a target KB compression size or output format below:</blockquote>"
    )
    if msg_id:
        await edit_message_text(chat_id, msg_id, text, parse_mode="HTML", reply_markup=_studio_markup(key))
    else:
        await send_message(chat_id, text, parse_mode="HTML", reply_markup=_studio_markup(key), reply_to_message_id=reply_to_message_id)


async def start_image_studio(chat_id: int, msg_id: int, user_id: int):
    await mode_manager.clear_all_modes(chat_id, user_id)
    res = await send_message(
        chat_id,
        (
            f"<blockquote>🖼️ <b>{config.BOT_NAME} • Image Studio</b></blockquote>\n"
            f"<blockquote>Send any photo or image file now to compress (KB) or convert format!</blockquote>"
        ),
        parse_mode="HTML",
        reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "img_cancel", "style": "danger"}]]},
        reply_to_message_id=msg_id,
    )
    img_sessions[user_id] = {
        "mode": "awaiting_photo",
        "key": "",
        "prompt_msg_id": res["result"]["message_id"] if (res and res.get("ok")) else None,
    }


async def _process_compress(chat_id: int, msg_id: int, file_id: str, target_kb: int, reply_to_id: int = None):
    prog_res = await send_message(
        chat_id,
        f"<blockquote>🗜️ <b>Compressing to {target_kb} KB...</b></blockquote>\n<blockquote><code>⠋</code> <code>{_make_bar(30)}</code> <b>30%</b></blockquote>",
        parse_mode="HTML",
        reply_to_message_id=reply_to_id or msg_id,
    )
    prog_id = prog_res["result"]["message_id"] if (prog_res and prog_res.get("ok")) else None

    await send_chat_action(chat_id, "upload_document")
    raw = await download_tg_file_bytes(file_id, max_bytes=20 * 1024 * 1024)
    if not raw:
        err_html = "<blockquote>❌ Failed to download image (max 20MB).</blockquote>"
        if prog_id:
            await edit_message_text(chat_id, prog_id, err_html, parse_mode="HTML", reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]})
        return

    if prog_id:
        try:
            await edit_message_text(
                chat_id,
                prog_id,
                f"<blockquote>🗜️ <b>Optimizing Quality...</b></blockquote>\n<blockquote><code>⠹</code> <code>{_make_bar(75)}</code> <b>75%</b></blockquote>",
                parse_mode="HTML",
            )
        except Exception:
            pass

    out_bytes = await asyncio.to_thread(_compress_to_target_kb_sync, raw, target_kb)

    if prog_id:
        try:
            await edit_message_text(
                chat_id,
                prog_id,
                f"<blockquote>🗜️ <b>Compressed Image Ready</b></blockquote>\n<blockquote><code>✓</code> <code>{_make_bar(100)}</code> <b>100%</b></blockquote>",
                parse_mode="HTML",
            )
            await asyncio.sleep(0.25)
            await delete_message(chat_id, prog_id)
        except Exception:
            pass

    await send_file_bytes(
        "sendDocument",
        "document",
        chat_id,
        out_bytes,
        f"synva_{target_kb}kb.jpg",
        "image/jpeg",
        caption=(
            f"<blockquote>🗜️ <b>Image Compressed</b></blockquote>\n"
            f"<blockquote>┌─ 🎯 Target: <code>{target_kb} KB</code>\n"
            f"└─ 📦 Output: <code>{html.escape(format_size(len(out_bytes)))}</code></blockquote>"
        ),
        reply_to_message_id=reply_to_id or msg_id,
        reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
    )


async def _process_convert(chat_id: int, msg_id: int, file_id: str, fmt: str):
    prog_res = await send_message(
        chat_id,
        f"<blockquote>🖼️ <b>Converting to {html.escape(fmt.upper())}...</b></blockquote>\n<blockquote><code>⠋</code> <code>{_make_bar(35)}</code> <b>35%</b></blockquote>",
        parse_mode="HTML",
        reply_to_message_id=msg_id,
    )
    prog_id = prog_res["result"]["message_id"] if (prog_res and prog_res.get("ok")) else None

    await send_chat_action(chat_id, "upload_document")
    raw = await download_tg_file_bytes(file_id, max_bytes=20 * 1024 * 1024)
    if not raw:
        if prog_id:
            await edit_message_text(chat_id, prog_id, "<blockquote>❌ Failed to fetch image.</blockquote>", parse_mode="HTML", reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]})
        return

    out_bytes, out_name, out_mime, out_lbl = await asyncio.to_thread(_convert_format_sync, raw, fmt)

    if prog_id:
        try:
            await edit_message_text(
                chat_id,
                prog_id,
                f"<blockquote>🖼️ <b>{html.escape(out_lbl)} Ready</b></blockquote>\n<blockquote><code>✓</code> <code>{_make_bar(100)}</code> <b>100%</b></blockquote>",
                parse_mode="HTML",
            )
            await asyncio.sleep(0.25)
            await delete_message(chat_id, prog_id)
        except Exception:
            pass

    await send_file_bytes(
        "sendDocument",
        "document",
        chat_id,
        out_bytes,
        out_name,
        out_mime,
        caption=(
            f"<blockquote>🖼️ <b>Converted to {html.escape(out_lbl)}</b></blockquote>\n"
            f"<blockquote>📦 Size: <code>{html.escape(format_size(len(out_bytes)))}</code></blockquote>"
        ),
        reply_to_message_id=msg_id,
        reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
    )


async def handle_callback(cq: dict, chat_id: int, msg_id: int, user_id: int, data: str) -> bool:
    if not data.startswith("img_"):
        return False

    if data == "img_cancel":
        img_sessions.pop(user_id, None)
        await answer_callback_query(cq["id"], "❌ Cancelled", show_alert=False)
        try:
            await delete_message(chat_id, msg_id)
        except Exception:
            pass
        return True

    if data.startswith("img_menu:"):
        key = data.split(":", 1)[1]
        fid = await _resolve_file_id(key)
        if not fid:
            await answer_callback_query(cq["id"], "⚠️ Image expired. Send the photo again.", show_alert=True)
            return True
        await answer_callback_query(cq["id"], "", show_alert=False)
        await _send_studio_menu(chat_id, None, key, reply_to_message_id=msg_id)
        return True

    if data.startswith("img_kb_ask:"):
        key = data.split(":", 1)[1]
        fid = await _resolve_file_id(key)
        if not fid:
            await answer_callback_query(cq["id"], "⚠️ Image expired. Send the photo again.", show_alert=True)
            return True
        await mode_manager.clear_all_modes(chat_id, user_id)
        await answer_callback_query(cq["id"], "", show_alert=False)
        res = await send_message(
            chat_id,
            "<blockquote>✏️ <b>Custom Target Size</b></blockquote>\n<blockquote>Send target size in KB (between <code>10</code> and <code>5000</code>, e.g. <code>150</code>):</blockquote>",
            parse_mode="HTML",
            reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "img_cancel", "style": "danger"}]]},
            reply_to_message_id=msg_id,
        )
        img_sessions[user_id] = {
            "mode": "awaiting_kb",
            "key": key,
            "file_id": fid,
            "prompt_msg_id": res["result"]["message_id"] if (res and res.get("ok")) else None,
        }
        return True

    if data.startswith("img_kb:"):
        _, kb_str, key = data.split(":", 2)
        fid = await _resolve_file_id(key)
        if not fid:
            await answer_callback_query(cq["id"], "⚠️ Image expired. Send the photo again.", show_alert=True)
            return True
        target_kb = int(kb_str) if kb_str.isdigit() else 100
        await answer_callback_query(cq["id"], f"🗜️ Compressing to {target_kb} KB...", show_alert=False)
        await _process_compress(chat_id, msg_id, fid, target_kb)
        return True

    if data.startswith("img_fmt:"):
        _, fmt, key = data.split(":", 2)
        fid = await _resolve_file_id(key)
        if not fid:
            await answer_callback_query(cq["id"], "⚠️ Image expired. Send the photo again.", show_alert=True)
            return True
        await answer_callback_query(cq["id"], f"🖼️ Converting to {fmt.upper()}...", show_alert=False)
        await _process_convert(chat_id, msg_id, fid, fmt)
        return True

    return False


async def handle_message(chat_id: int, msg: dict, user_id: int, text: str) -> bool:
    if user_id not in img_sessions:
        return False

    sess = img_sessions[user_id]
    msg_id = msg["message_id"]
    mode = sess.get("mode")

    if mode == "awaiting_photo":
        fid = ""
        if msg.get("photo"):
            fid = msg["photo"][-1]["file_id"]
        elif msg.get("document") and str(msg["document"].get("mime_type") or "").startswith("image/"):
            fid = msg["document"]["file_id"]
        if not fid:
            return False

        if sess.get("prompt_msg_id"):
            try:
                await delete_message(chat_id, sess["prompt_msg_id"])
            except Exception:
                pass
        img_sessions.pop(user_id, None)
        key = _cache_image_ref(fid)
        await _send_studio_menu(chat_id, None, key, reply_to_message_id=msg_id)
        return True

    if mode == "awaiting_kb" and text:
        val = text.strip().lower().replace("kb", "").strip()
        if not val.isdigit() or int(val) < 10 or int(val) > 5000:
            await send_message(
                chat_id,
                "<blockquote>⚠️ Send a valid number between <code>10</code> and <code>5000</code> KB.</blockquote>",
                parse_mode="HTML",
                reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "img_cancel", "style": "danger"}]]},
                reply_to_message_id=msg_id,
            )
            return True

        target_kb = int(val)
        fid = sess.get("file_id") or await _resolve_file_id(sess.get("key", ""))
        if sess.get("prompt_msg_id"):
            try:
                await delete_message(chat_id, sess["prompt_msg_id"])
            except Exception:
                pass
        img_sessions.pop(user_id, None)
        if fid:
            await _process_compress(chat_id, msg_id, fid, target_kb, reply_to_id=msg_id)
        return True

    return False
