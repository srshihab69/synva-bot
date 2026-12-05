import asyncio
import io
import time

from PIL import Image, ImageDraw, ImageFont

from core import config, mode_manager
from core.telegram_api import (
    answer_callback_query,
    delete_message,
    download_tg_file_bytes,
    edit_message_text,
    send_chat_action,
    send_file_bytes,
    send_message,
)

MAX_PDF_PHOTOS = 100
pdf_ui_state = {}
pdf_user_locks = {}


def get_pdf_lock(user_id: int) -> asyncio.Lock:
    if user_id not in pdf_user_locks:
        pdf_user_locks[user_id] = asyncio.Lock()
    return pdf_user_locks[user_id]


def build_loading_bar(count: int, width: int = 10) -> str:
    step = (count % width) or width if count > 0 else 0
    return f"[{'▓' * step}{'░' * (width - step)}]"


def build_percent_bar(done: int, total: int, width: int = 10) -> str:
    total = max(total, 1)
    filled = min(width, max(0, round((done / total) * width)))
    return f"[{'▓' * filled}{'░' * (width - filled)}]"


def reset_pdf_ui(user_id: int) -> dict:
    state = pdf_ui_state.pop(user_id, None)
    if state:
        task = state.get("debounce_task")
        if task and not task.done():
            task.cancel()
    return state


def _get_footer_font(size: int):
    for font_name in (
        "DejaVuSans.ttf",
        "arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ):
        try:
            return ImageFont.truetype(font_name, size)
        except Exception:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def images_to_pdf_bytes(images_bytes: list, footer_text: str = "") -> bytes:
    if not footer_text:
        footer_text = f"Powered by {config.BOT_NAME}"
    pil_images = []
    max_dim = 1600 if len(images_bytes) > 20 else 2400
    for raw in images_bytes:
        try:
            img = Image.open(io.BytesIO(raw))
            if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                rgba = img.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[3])
                rgb = bg
            else:
                rgb = img.convert("RGB")
            if max(rgb.size) > max_dim:
                rgb.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
            pil_images.append(rgb)
        except Exception:
            continue
    if not pil_images:
        return b""

    if footer_text:
        last_img = pil_images[-1]
        w, h = last_img.size
        footer_h = max(36, int(w * 0.055))
        canvas = Image.new("RGB", (w, h + footer_h), (255, 255, 255))
        canvas.paste(last_img, (0, 0))

        draw = ImageDraw.Draw(canvas)
        font_size = max(12, int(footer_h * 0.42))
        font = _get_footer_font(font_size)
        bbox = draw.textbbox((0, 0), footer_text, font=font)
        text_w = bbox[2] - bbox[0]
        text_h = bbox[3] - bbox[1]
        text_x = (w - text_w) // 2
        text_y = h + (footer_h - text_h) // 2 - bbox[1]
        draw.text((text_x, text_y), footer_text, fill=(156, 163, 175), font=font)
        pil_images[-1] = canvas

    buf = io.BytesIO()
    first = pil_images[0]
    rest = pil_images[1:]
    first.save(buf, format="PDF", save_all=True, append_images=rest, quality=80)
    return buf.getvalue()


async def finalize_pdf_bucket(chat_id: int, user_id: int, delay: float = 2.0):
    try:
        await asyncio.sleep(delay)
    except asyncio.CancelledError:
        return

    lock = get_pdf_lock(user_id)
    async with lock:
        state = pdf_ui_state.get(user_id)
        if not state or state.get("debounce_task") is not asyncio.current_task():
            return

        photo_ids = config.pdf_sessions.get(user_id)
        status_msg_id = state.get("status_msg_id")
        if not photo_ids or not status_msg_id:
            return

        count = len(photo_ids)
        limit_note = f"\n⚠️ <i>Max limit ({MAX_PDF_PHOTOS} photos) reached.</i>" if count >= MAX_PDF_PHOTOS else ""
        ready_text = (
            f"<blockquote>✅ <b>{count} Photo(s) Ready!</b></blockquote>\n"
            f"<blockquote>Send more photos anytime or tap <b>Generate PDF</b> below.{limit_note}</blockquote>"
        )
        kb = {
            "inline_keyboard": [
                [{"text": f"✅ Generate PDF ({count})", "callback_data": "make_pdf", "style": "success"}],
                [{"text": "❌ Cancel", "callback_data": "cancel_pdf", "style": "danger"}],
            ]
        }
        try:
            await edit_message_text(chat_id, status_msg_id, ready_text, parse_mode="HTML", reply_markup=kb)
            state["finalized"] = True
            state["last_edit_ts"] = time.monotonic()
        except Exception:
            pass


async def start_pdf_mode(chat_id: int, msg_id: int, user_id: int, msg: dict = None):
    msg = msg or {}
    r_msg = msg.get("reply_to_message") or {}
    if r_msg.get("photo") or msg.get("photo"):
        p_obj = (msg.get("photo") or r_msg.get("photo"))[-1]
        await send_chat_action(chat_id, "upload_document")
        raw = await download_tg_file_bytes(p_obj["file_id"])
        if raw:
            pdf_bytes = await asyncio.to_thread(images_to_pdf_bytes, [raw])
            await send_file_bytes(
                "sendDocument",
                "document",
                chat_id,
                pdf_bytes,
                f"{config.BOT_NAME}_Photo.pdf",
                "application/pdf",
                caption="<blockquote>📄 <b>PDF Generated (1 page)</b></blockquote>",
                reply_to_message_id=msg_id,
                reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
            )
            return

    await mode_manager.clear_all_modes(chat_id, user_id)
    config.pdf_sessions[user_id] = []
    prompt_res = await send_message(
        chat_id,
        f"<blockquote>📄 <b>Multi-Photo PDF Mode Started</b></blockquote>\n<blockquote>Send up to <b>{MAX_PDF_PHOTOS} photos</b> at once, then tap <b>Generate PDF</b>!</blockquote>",
        parse_mode="HTML",
        reply_markup={
            "inline_keyboard": [
                [{"text": "❌ Cancel", "callback_data": "cancel_pdf", "style": "danger"}]
            ]
        },
        reply_to_message_id=msg_id,
    )
    if prompt_res and prompt_res.get("ok"):
        pdf_ui_state[user_id] = {
            "status_msg_id": None,
            "prompt_msg_id": prompt_res["result"]["message_id"],
            "last_edit_ts": 0.0,
            "debounce_task": None,
            "finalized": False,
        }


async def handle_photo(chat_id: int, msg: dict, user_id: int) -> bool:
    if user_id not in config.pdf_sessions or not msg.get("photo"):
        return False

    msg_id = msg["message_id"]
    lock = get_pdf_lock(user_id)
    async with lock:
        if user_id not in config.pdf_sessions:
            return False
        bucket = config.pdf_sessions[user_id]
        if len(bucket) < MAX_PDF_PHOTOS:
            bucket.append(msg["photo"][-1]["file_id"])
        count = len(bucket)

        state = pdf_ui_state.setdefault(
            user_id,
            {
                "status_msg_id": None,
                "prompt_msg_id": None,
                "last_edit_ts": 0.0,
                "debounce_task": None,
                "finalized": False,
            },
        )

        old_task = state.get("debounce_task")
        if old_task and not old_task.done():
            old_task.cancel()

        if state.get("finalized") and state.get("status_msg_id"):
            try:
                await delete_message(chat_id, state["status_msg_id"])
            except Exception:
                pass
            state["status_msg_id"] = None
            state["finalized"] = False

        if state.get("prompt_msg_id"):
            try:
                await delete_message(chat_id, state["prompt_msg_id"])
            except Exception:
                pass
            state["prompt_msg_id"] = None

        loading_text = (
            f"<blockquote>📥 <b>Loading photos into bucket...</b></blockquote>\n"
            f"<blockquote><code>{build_loading_bar(count)}</code>\n"
            f"🖼️ <b>{count}</b> photo(s) queued (Max {MAX_PDF_PHOTOS})</blockquote>"
        )
        cancel_kb = {
            "inline_keyboard": [
                [{"text": "❌ Cancel", "callback_data": "cancel_pdf", "style": "danger"}]
            ]
        }

        if not state.get("status_msg_id"):
            res = await send_message(
                chat_id,
                loading_text,
                parse_mode="HTML",
                reply_markup=cancel_kb,
                reply_to_message_id=msg_id,
            )
            if res and res.get("ok"):
                state["status_msg_id"] = res["result"]["message_id"]
                state["last_edit_ts"] = time.monotonic()
        else:
            now = time.monotonic()
            if now - state.get("last_edit_ts", 0.0) >= 1.5:
                state["last_edit_ts"] = now
                try:
                    await edit_message_text(
                        chat_id,
                        state["status_msg_id"],
                        loading_text,
                        parse_mode="HTML",
                        reply_markup=cancel_kb,
                    )
                except Exception:
                    pass

        state["debounce_task"] = asyncio.create_task(finalize_pdf_bucket(chat_id, user_id, delay=2.0))
    return True


async def handle_callback(cq: dict, chat_id: int, msg_id: int, user_id: int, data: str) -> bool:
    if data == "cancel_pdf":
        config.pdf_sessions.pop(user_id, None)
        reset_pdf_ui(user_id)
        await answer_callback_query(cq["id"], "❌ Cancelled", show_alert=False)
        await delete_message(chat_id, msg_id)
        return True

    if data == "make_pdf":
        lock = get_pdf_lock(user_id)
        async with lock:
            photo_ids = list(config.pdf_sessions.get(user_id, []))
            if not photo_ids:
                await answer_callback_query(cq["id"], "⚠️ Send at least 1 photo first!", show_alert=True)
                return True
            config.pdf_sessions.pop(user_id, None)
            reset_pdf_ui(user_id)

        await answer_callback_query(cq["id"], "📄 Creating PDF...", show_alert=False)
        await send_chat_action(chat_id, "upload_document")

        target_ids = photo_ids[:MAX_PDF_PHOTOS]
        total = len(target_ids)
        results = [None] * total
        done = 0
        last_edit = 0.0
        sem = asyncio.Semaphore(5)

        try:
            await edit_message_text(
                chat_id,
                msg_id,
                (
                    f"<blockquote>⏳ <b>Downloading Photos...</b></blockquote>\n"
                    f"<blockquote><code>{build_percent_bar(0, total)}</code> <b>0/{total}</b> (0%)</blockquote>"
                ),
                parse_mode="HTML",
            )
            last_edit = time.monotonic()
        except Exception:
            pass

        async def fetch_one(idx: int, fid: str):
            nonlocal done, last_edit
            async with sem:
                data_bytes = await download_tg_file_bytes(fid)
            results[idx] = data_bytes
            done += 1
            now = time.monotonic()
            if done == total or (now - last_edit >= 1.5):
                last_edit = now
                pct = min(90, int((done / total) * 90))
                try:
                    await edit_message_text(
                        chat_id,
                        msg_id,
                        (
                            f"<blockquote>⏳ <b>Downloading Photos...</b></blockquote>\n"
                            f"<blockquote><code>{build_percent_bar(pct, 100)}</code> <b>{done}/{total}</b> ({pct}%)</blockquote>"
                        ),
                        parse_mode="HTML",
                    )
                except Exception:
                    pass

        await asyncio.gather(*(fetch_one(i, fid) for i, fid in enumerate(target_ids)))
        raw_list = [b for b in results if b]

        if not raw_list:
            await edit_message_text(
                chat_id,
                msg_id,
                "<blockquote>❌ Could not build PDF from the selected photos.</blockquote>",
                parse_mode="HTML",
                reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
            )
            return True

        try:
            await edit_message_text(
                chat_id,
                msg_id,
                (
                    f"<blockquote>⚙️ <b>Generating PDF ({len(raw_list)} pages)...</b></blockquote>\n"
                    f"<blockquote><code>{build_percent_bar(95, 100)}</code> <b>95%</b> • Building pages...</blockquote>"
                ),
                parse_mode="HTML",
            )
        except Exception:
            pass

        pdf_bytes = await asyncio.to_thread(images_to_pdf_bytes, raw_list)

        try:
            await edit_message_text(
                chat_id,
                msg_id,
                (
                    f"<blockquote>📄 <b>PDF Ready ({len(raw_list)} pages)</b></blockquote>\n"
                    f"<blockquote><code>{build_percent_bar(100, 100)}</code> <b>100%</b> • Uploading...</blockquote>"
                ),
                parse_mode="HTML",
            )
            await asyncio.sleep(0.25)
        except Exception:
            pass

        await send_file_bytes(
            "sendDocument",
            "document",
            chat_id,
            pdf_bytes,
            f"{config.BOT_NAME}_Photos.pdf",
            "application/pdf",
            caption=f"<blockquote>📄 <b>PDF Ready ({len(raw_list)} pages)</b></blockquote>",
            reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
        )
        try:
            await delete_message(chat_id, msg_id)
        except Exception:
            pass
        return True

    return False