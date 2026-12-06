import asyncio
import html
import io
import os
import time

from fpdf import FPDF
from PIL import Image, ImageDraw, ImageFont
from pypdf import PdfReader, PdfWriter

from core import config, database, mode_manager
from core.telegram_api import (
    answer_callback_query,
    delete_message,
    download_tg_file_bytes,
    edit_message_text,
    format_size,
    get_session,
    send_chat_action,
    send_file_bytes,
    send_message,
)

MAX_PDF_PHOTOS = 100
MAX_MERGE_PDFS = 20

pdf_ui_state = {}
pdf_user_locks = {}
pdf_pro_sessions = {}

_FONT_CACHE_DIR = "/tmp/synva_fonts"
_BN_FONT_URL = "https://github.com/googlefonts/noto-fonts/raw/main/hinted/ttf/NotoSansBengali/NotoSansBengali-Regular.ttf"
_EN_FONT_URL = "https://github.com/googlefonts/noto-fonts/raw/main/hinted/ttf/NotoSans/NotoSans-Regular.ttf"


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


async def _ensure_fonts() -> tuple:
    os.makedirs(_FONT_CACHE_DIR, exist_ok=True)
    bn_path = os.path.join(_FONT_CACHE_DIR, "NotoSansBengali-Regular.ttf")
    en_path = os.path.join(_FONT_CACHE_DIR, "NotoSans-Regular.ttf")
    session = get_session()
    for url, path in ((_BN_FONT_URL, bn_path), (_EN_FONT_URL, en_path)):
        if not os.path.exists(path) and session is not None:
            try:
                async with session.get(url) as resp:
                    if resp.status == 200:
                        data = await resp.read()
                        if len(data) > 10000:
                            with open(path, "wb") as f:
                                f.write(data)
            except Exception:
                pass
    return (bn_path if os.path.exists(bn_path) else ""), (en_path if os.path.exists(en_path) else "")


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


def _clean_bmp(s: str) -> str:
    return "".join(ch for ch in s if ord(ch) <= 0xFFFF)


def _text_to_pdf_sync(text: str, theme: str, bn_font: str, en_font: str) -> tuple:
    themes = {
        "light": ((255, 255, 255), (24, 24, 27), (241, 245, 249), (100, 116, 139)),
        "dark": ((15, 23, 42), (241, 245, 249), (30, 41, 59), (148, 163, 184)),
        "cream": ((253, 248, 238), (41, 37, 36), (242, 234, 218), (120, 113, 108)),
    }
    bg_col, fg_col, code_bg, muted_col = themes.get(theme, themes["light"])

    class ThemedPDF(FPDF):
        def header(self):
            self.set_fill_color(*bg_col)
            self.rect(0, 0, self.w, self.h, style="F")

        def footer(self):
            self.set_y(-14)
            self.set_text_color(*muted_col)
            self.set_font("MainEn", size=9)
            self.cell(0, 8, f"Powered by {config.BOT_NAME}   |   Page {self.page_no()}/{{nb}}", align="C")

    pdf = ThemedPDF(format="A4", unit="mm")
    pdf.alias_nb_pages()
    pdf.set_margins(16, 16, 16)
    pdf.set_auto_page_break(auto=True, margin=18)
    pdf.set_text_shaping(True)

    fallback_ttf = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    main_en = en_font if en_font else (bn_font or fallback_ttf)
    main_bn = bn_font if bn_font else main_en

    pdf.add_font("MainEn", fname=main_en)
    if main_bn != main_en:
        pdf.add_font("MainBn", fname=main_bn)
        pdf.set_fallback_fonts(["MainEn"])
        active_font = "MainBn"
    else:
        active_font = "MainEn"

    pdf.add_page()
    pdf.set_font(active_font, size=11)
    pdf.set_text_color(*fg_col)

    cleaned = _clean_bmp(text)
    in_code = False
    for raw_line in cleaned.splitlines():
        line = raw_line.rstrip()
        if line.strip().startswith("```"):
            in_code = not in_code
            pdf.ln(2)
            continue

        if in_code:
            pdf.set_fill_color(*code_bg)
            pdf.set_font(active_font, size=9.5)
            pdf.multi_cell(0, 6, line or " ", fill=True, new_x="LMARGIN", new_y="NEXT")
            pdf.set_font(active_font, size=11)
            continue

        stripped = line.strip()
        if stripped.startswith("#"):
            lvl = len(stripped) - len(stripped.lstrip("#"))
            heading = stripped.lstrip("# ").replace("**", "")
            hsize = 16 if lvl == 1 else (14 if lvl == 2 else 12.5)
            pdf.ln(2)
            pdf.set_font(active_font, size=hsize)
            pdf.multi_cell(0, 8, heading, new_x="LMARGIN", new_y="NEXT")
            pdf.set_font(active_font, size=11)
            pdf.ln(1)
            continue

        if not stripped:
            pdf.ln(4)
            continue

        clean_ln = stripped.replace("**", "")
        if clean_ln.startswith("- ") or clean_ln.startswith("* "):
            clean_ln = "• " + clean_ln[2:]
        pdf.multi_cell(0, 6.8, clean_ln, new_x="LMARGIN", new_y="NEXT")

    out_bytes = bytes(pdf.output())
    return out_bytes, pdf.page_no()


def _merge_pdfs_sync(pdf_bytes_list: list) -> tuple:
    writer = PdfWriter()
    added_pages = 0
    for raw in pdf_bytes_list:
        try:
            reader = PdfReader(io.BytesIO(raw))
            if reader.is_encrypted:
                try:
                    reader.decrypt("")
                except Exception:
                    return b"", "One of the PDF files is password-protected."
            for page in reader.pages:
                writer.add_page(page)
                added_pages += 1
        except Exception:
            continue
    if added_pages == 0:
        return b"", "No valid PDF pages found."
    buf = io.BytesIO()
    writer.write(buf)
    out = buf.getvalue()
    if len(out) > config.MAX_UPLOAD_BYTES:
        return b"", f"Merged PDF exceeds {config.MAX_UPLOAD_MB}MB limit."
    return out, str(added_pages)


def _lock_pdf_sync(raw_bytes: bytes, password: str) -> tuple:
    try:
        reader = PdfReader(io.BytesIO(raw_bytes))
        if reader.is_encrypted:
            return b"", "This PDF is already password-protected. Unlock it first."
        writer = PdfWriter()
        for page in reader.pages:
            writer.add_page(page)
        writer.encrypt(password, algorithm="AES-256")
        buf = io.BytesIO()
        writer.write(buf)
        return buf.getvalue(), ""
    except Exception:
        return b"", "Could not lock this PDF file."


def _unlock_pdf_sync(raw_bytes: bytes, password: str) -> tuple:
    try:
        reader = PdfReader(io.BytesIO(raw_bytes))
        if reader.is_encrypted:
            res = reader.decrypt(password)
            if not res:
                return b"", "Incorrect password! Please try again."
        writer = PdfWriter()
        for page in reader.pages:
            writer.add_page(page)
        buf = io.BytesIO()
        writer.write(buf)
        return buf.getvalue(), ""
    except Exception:
        return b"", "Failed to unlock this PDF file."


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


async def _send_single_photo_pdf(chat_id: int, msg_id: int, file_id: str):
    await send_chat_action(chat_id, "upload_document")
    raw = await download_tg_file_bytes(file_id)
    if not raw:
        await send_message(
            chat_id,
            "<blockquote>❌ Could not fetch photo to create PDF.</blockquote>",
            parse_mode="HTML",
            reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
            reply_to_message_id=msg_id,
        )
        return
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


def _is_pdf_doc(doc: dict) -> bool:
    if not doc or not doc.get("file_id"):
        return False
    mime = str(doc.get("mime_type") or "").lower()
    fname = str(doc.get("file_name") or "").lower()
    return mime == "application/pdf" or fname.endswith(".pdf")


def _is_text_file_doc(doc: dict) -> bool:
    if not doc or not doc.get("file_id"):
        return False
    fsize = doc.get("file_size") or 0
    if fsize > 256 * 1024:
        return False
    mime = str(doc.get("mime_type") or "").lower()
    fname = str(doc.get("file_name") or "").lower()
    return mime.startswith("text/") or fname.endswith((".txt", ".md", ".py", ".json", ".csv", ".log"))


def _pro_pdf_menu_markup() -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "📸 Photos→PDF", "callback_data": "pdf_pro_mode:photos", "style": "success"},
                {"text": "📝 Text→PDF", "callback_data": "pdf_pro_mode:tpdf", "style": "success"},
            ],
            [{"text": "📑 Merge PDFs", "callback_data": "pdf_pro_mode:merge", "style": "primary"}],
            [
                {"text": "🔐 Lock", "callback_data": "pdf_pro_mode:lock", "style": "primary"},
                {"text": "🔓 Unlock", "callback_data": "pdf_pro_mode:unlock", "style": "primary"},
            ],
            [{"text": "❌ Cancel", "callback_data": "pdf_pro_cancel", "style": "danger"}],
        ]
    }


async def start_text_to_pdf(chat_id: int, msg_id: int, user_id: int, prefill_text: str = ""):
    await mode_manager.clear_all_modes(chat_id, user_id)
    res = await send_message(
        chat_id,
        (
            f"<blockquote>📝 <b>{config.BOT_NAME} • Text to PDF</b></blockquote>\n"
            f"<blockquote>Choose your document theme below (supports Bengali, English, Markdown &amp; Code):</blockquote>"
        ),
        parse_mode="HTML",
        reply_markup={
            "inline_keyboard": [
                [
                    {"text": "📄 Classic", "callback_data": "pdf_pro_tpdf_th:light", "style": "success"},
                    {"text": "🌙 Dark", "callback_data": "pdf_pro_tpdf_th:dark", "style": "primary"},
                ],
                [{"text": "📜 Warm Cream", "callback_data": "pdf_pro_tpdf_th:cream", "style": "primary"}],
                [{"text": "❌ Cancel", "callback_data": "pdf_pro_cancel", "style": "danger"}],
            ]
        },
        reply_to_message_id=msg_id,
    )
    pdf_pro_sessions[user_id] = {
        "mode": "awaiting_tpdf_theme",
        "theme": "light",
        "pending_text": prefill_text[:30000],
        "files": [],
        "file_id": "",
        "prompt_msg_id": res["result"]["message_id"] if (res and res.get("ok")) else None,
        "status_msg_id": None,
    }


async def _generate_text_pdf_file(chat_id: int, msg_id: int, text: str, theme: str, reuse_msg_id: int = None):
    init_html = f"<blockquote>📝 <b>Building PDF...</b></blockquote>\n<blockquote><code>⠋</code> <code>{build_percent_bar(30, 100)}</code> <b>30%</b></blockquote>"
    if reuse_msg_id:
        prog_id = reuse_msg_id
        try:
            await edit_message_text(chat_id, prog_id, init_html, parse_mode="HTML")
        except Exception:
            prog_id = None
    else:
        res = await send_message(chat_id, init_html, parse_mode="HTML", reply_to_message_id=msg_id)
        prog_id = res["result"]["message_id"] if (res and res.get("ok")) else None

    await send_chat_action(chat_id, "upload_document")
    bn_font, en_font = await _ensure_fonts()
    pdf_bytes, pages = await asyncio.to_thread(_text_to_pdf_sync, text, theme, bn_font, en_font)

    if prog_id:
        try:
            await edit_message_text(
                chat_id,
                prog_id,
                f"<blockquote>📄 <b>PDF Ready ({pages} pages)</b></blockquote>\n<blockquote><code>✓</code> <code>{build_percent_bar(100, 100)}</code> <b>100%</b></blockquote>",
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
        pdf_bytes,
        f"{config.BOT_NAME}_Document.pdf",
        "application/pdf",
        caption=(
            f"<blockquote>📝 <b>Text PDF Ready</b></blockquote>\n"
            f"<blockquote>┌─ 📄 Pages: <code>{pages}</code>\n"
            f"└─ 📦 Size: <code>{html.escape(format_size(len(pdf_bytes)))}</code></blockquote>"
        ),
        reply_to_message_id=None if reuse_msg_id else msg_id,
        reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
    )


async def start_pdf_mode(chat_id: int, msg_id: int, user_id: int, msg: dict = None):
    msg = msg or {}
    r_msg = msg.get("reply_to_message") or {}
    if r_msg.get("photo") or msg.get("photo"):
        p_obj = (msg.get("photo") or r_msg.get("photo"))[-1]
        await _send_single_photo_pdf(chat_id, msg_id, p_obj["file_id"])
        return

    doc_obj = msg.get("document") or r_msg.get("document")
    if _is_pdf_doc(doc_obj):
        await mode_manager.clear_all_modes(chat_id, user_id)
        pdf_pro_sessions[user_id] = {
            "mode": "choose_doc_action",
            "file_id": doc_obj["file_id"],
            "files": [doc_obj["file_id"]],
            "prompt_msg_id": None,
            "status_msg_id": None,
        }
        res = await send_message(
            chat_id,
            "<blockquote>📄 <b>Pro PDF Studio</b></blockquote>\n<blockquote>Choose an action for this PDF document below:</blockquote>",
            parse_mode="HTML",
            reply_markup={
                "inline_keyboard": [
                    [
                        {"text": "🔐 Lock", "callback_data": "pdf_pro_doc:lock", "style": "primary"},
                        {"text": "🔓 Unlock", "callback_data": "pdf_pro_doc:unlock", "style": "primary"},
                    ],
                    [{"text": "📑 Merge PDFs", "callback_data": "pdf_pro_doc:merge", "style": "success"}],
                    [{"text": "❌ Cancel", "callback_data": "pdf_pro_cancel", "style": "danger"}],
                ]
            },
            reply_to_message_id=msg_id,
        )
        if res and res.get("ok"):
            pdf_pro_sessions[user_id]["prompt_msg_id"] = res["result"]["message_id"]
        return

    await mode_manager.clear_all_modes(chat_id, user_id)
    res = await send_message(
        chat_id,
        (
            f"<blockquote>📄 <b>{config.BOT_NAME} • Pro PDF Studio</b></blockquote>\n"
            f"<blockquote>Create PDFs from Photos or Text, Merge multiple PDFs, or Lock/Unlock files:</blockquote>"
        ),
        parse_mode="HTML",
        reply_markup=_pro_pdf_menu_markup(),
        reply_to_message_id=msg_id,
    )
    pdf_pro_sessions[user_id] = {
        "mode": "menu",
        "files": [],
        "file_id": "",
        "prompt_msg_id": res["result"]["message_id"] if (res and res.get("ok")) else None,
        "status_msg_id": None,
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


async def handle_pro_message(chat_id: int, msg: dict, user_id: int, text: str) -> bool:
    if user_id not in pdf_pro_sessions:
        return False

    sess = pdf_pro_sessions[user_id]
    mode = sess.get("mode")
    msg_id = msg["message_id"]

    if mode == "awaiting_tpdf_text":
        tpdf_text = text.strip()
        if not tpdf_text and _is_text_file_doc(msg.get("document")):
            raw_doc = await download_tg_file_bytes(msg["document"]["file_id"], max_bytes=256 * 1024)
            if raw_doc:
                tpdf_text = raw_doc.decode("utf-8", errors="replace")[:30000]
        if not tpdf_text:
            return False
        theme = sess.get("theme") or "light"
        if sess.get("prompt_msg_id"):
            try:
                await delete_message(chat_id, sess["prompt_msg_id"])
            except Exception:
                pass
        pdf_pro_sessions.pop(user_id, None)
        await _generate_text_pdf_file(chat_id, msg_id, tpdf_text, theme)
        return True

    if mode == "awaiting_merge_pdfs" and _is_pdf_doc(msg.get("document")):
        fsize = msg["document"].get("file_size") or 0
        if fsize > 20 * 1024 * 1024:
            await send_message(
                chat_id,
                "<blockquote>⚠️ PDF exceeds 20MB bot limit and was skipped.</blockquote>",
                parse_mode="HTML",
                reply_to_message_id=msg_id,
            )
            return True

        files = sess.setdefault("files", [])
        if len(files) < MAX_MERGE_PDFS:
            files.append(msg["document"]["file_id"])
        count = len(files)

        if sess.get("prompt_msg_id"):
            try:
                await delete_message(chat_id, sess["prompt_msg_id"])
            except Exception:
                pass
            sess["prompt_msg_id"] = None

        status_text = (
            f"<blockquote>📑 <b>Merge PDF Bucket ({count}/{MAX_MERGE_PDFS})</b></blockquote>\n"
            f"<blockquote><code>{build_loading_bar(count)}</code>\n"
            f"Send more PDFs or tap <b>Merge Now</b> below!</blockquote>"
        )
        kb = {
            "inline_keyboard": [
                [{"text": f"✅ Merge PDFs ({count})", "callback_data": "pdf_pro_merge_go", "style": "success"}],
                [{"text": "❌ Cancel", "callback_data": "pdf_pro_cancel", "style": "danger"}],
            ]
        }
        if sess.get("status_msg_id"):
            try:
                await edit_message_text(chat_id, sess["status_msg_id"], status_text, parse_mode="HTML", reply_markup=kb)
            except Exception:
                pass
        else:
            res = await send_message(chat_id, status_text, parse_mode="HTML", reply_markup=kb, reply_to_message_id=msg_id)
            if res and res.get("ok"):
                sess["status_msg_id"] = res["result"]["message_id"]
        return True

    if mode in ("awaiting_lock_file", "awaiting_unlock_file") and _is_pdf_doc(msg.get("document")):
        fsize = msg["document"].get("file_size") or 0
        if fsize > 20 * 1024 * 1024:
            await send_message(
                chat_id,
                "<blockquote>⚠️ <b>File Too Large!</b> Please send a PDF under 20MB.</blockquote>",
                parse_mode="HTML",
                reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
                reply_to_message_id=msg_id,
            )
            return True

        if sess.get("prompt_msg_id"):
            try:
                await delete_message(chat_id, sess["prompt_msg_id"])
            except Exception:
                pass

        sess["file_id"] = msg["document"]["file_id"]
        sess["mode"] = "awaiting_lock_pw" if mode == "awaiting_lock_file" else "awaiting_unlock_pw"
        prompt_lbl = "🔐 <b>Set PDF Password</b>" if sess["mode"] == "awaiting_lock_pw" else "🔓 <b>Enter PDF Password</b>"
        prompt_desc = "Send the password you want to lock this PDF with:" if sess["mode"] == "awaiting_lock_pw" else "Send the current password to unlock this PDF:"
        res = await send_message(
            chat_id,
            f"<blockquote>{prompt_lbl}</blockquote>\n<blockquote>{prompt_desc}</blockquote>",
            parse_mode="HTML",
            reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "pdf_pro_cancel", "style": "danger"}]]},
            reply_to_message_id=msg_id,
        )
        sess["prompt_msg_id"] = res["result"]["message_id"] if (res and res.get("ok")) else None
        return True

    if mode in ("awaiting_lock_pw", "awaiting_unlock_pw") and text:
        pw = text.strip()
        fid = sess.get("file_id") or ""
        if not fid:
            pdf_pro_sessions.pop(user_id, None)
            return False

        try:
            await delete_message(chat_id, msg_id)
        except Exception:
            pass
        if sess.get("prompt_msg_id"):
            try:
                await delete_message(chat_id, sess["prompt_msg_id"])
            except Exception:
                pass

        action_lbl = "🔐 Locking PDF..." if mode == "awaiting_lock_pw" else "🔓 Unlocking PDF..."
        prog_res = await send_message(
            chat_id,
            f"<blockquote>{action_lbl}</blockquote>\n<blockquote><code>{build_percent_bar(35, 100)}</code> <b>35%</b></blockquote>",
            parse_mode="HTML",
        )
        prog_id = prog_res["result"]["message_id"] if (prog_res and prog_res.get("ok")) else None

        await send_chat_action(chat_id, "upload_document")
        raw = await download_tg_file_bytes(fid, max_bytes=20 * 1024 * 1024)
        if not raw:
            pdf_pro_sessions.pop(user_id, None)
            if prog_id:
                await edit_message_text(chat_id, prog_id, "<blockquote>❌ Failed to fetch PDF file.</blockquote>", parse_mode="HTML", reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]})
            return True

        if mode == "awaiting_lock_pw":
            out_bytes, err = await asyncio.to_thread(_lock_pdf_sync, raw, pw)
            out_name = f"{config.BOT_NAME}_Locked.pdf"
            done_caption = "<blockquote>🔐 <b>PDF Password Protected</b></blockquote>"
        else:
            out_bytes, err = await asyncio.to_thread(_unlock_pdf_sync, raw, pw)
            out_name = f"{config.BOT_NAME}_Unlocked.pdf"
            done_caption = "<blockquote>🔓 <b>PDF Unlocked</b></blockquote>"

        if not out_bytes:
            if mode == "awaiting_unlock_pw" and "Incorrect password" in err:
                if prog_id:
                    await delete_message(chat_id, prog_id)
                res = await send_message(
                    chat_id,
                    "<blockquote>❌ <b>Incorrect Password!</b> Try again or tap Cancel.</blockquote>",
                    parse_mode="HTML",
                    reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "pdf_pro_cancel", "style": "danger"}]]},
                )
                sess["prompt_msg_id"] = res["result"]["message_id"] if (res and res.get("ok")) else None
                return True
            pdf_pro_sessions.pop(user_id, None)
            if prog_id:
                await edit_message_text(chat_id, prog_id, f"<blockquote>❌ {html.escape(err)}</blockquote>", parse_mode="HTML", reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]})
            return True

        pdf_pro_sessions.pop(user_id, None)
        if prog_id:
            try:
                await edit_message_text(
                    chat_id,
                    prog_id,
                    f"<blockquote>📄 <b>PDF Ready</b></blockquote>\n<blockquote><code>{build_percent_bar(100, 100)}</code> <b>100%</b></blockquote>",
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
            "application/pdf",
            caption=done_caption,
            reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
        )
        return True

    return False


async def handle_callback(cq: dict, chat_id: int, msg_id: int, user_id: int, data: str) -> bool:
    if data == "cancel_pdf":
        config.pdf_sessions.pop(user_id, None)
        reset_pdf_ui(user_id)
        await answer_callback_query(cq["id"], "❌ Cancelled", show_alert=False)
        await delete_message(chat_id, msg_id)
        return True

    if data == "pdf_pro_cancel":
        pdf_pro_sessions.pop(user_id, None)
        await answer_callback_query(cq["id"], "❌ Cancelled", show_alert=False)
        await delete_message(chat_id, msg_id)
        return True

    if data.startswith("pdf_pro_tpdf_th:"):
        theme = data.split(":", 1)[1]
        sess = pdf_pro_sessions.get(user_id) or {}
        pending = sess.get("pending_text") or ""
        await answer_callback_query(cq["id"], f"✅ {theme.title()}", show_alert=False)
        if pending:
            pdf_pro_sessions.pop(user_id, None)
            await _generate_text_pdf_file(chat_id, msg_id, pending, theme, reuse_msg_id=msg_id)
            return True
        await edit_message_text(
            chat_id,
            msg_id,
            f"<blockquote>📝 <b>Theme: {html.escape(theme.title())}</b></blockquote>\n<blockquote>✍️ Send any text, Markdown, or .txt/.md file now to generate your PDF!</blockquote>",
            parse_mode="HTML",
            reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "pdf_pro_cancel", "style": "danger"}]]},
        )
        pdf_pro_sessions[user_id] = {
            "mode": "awaiting_tpdf_text",
            "theme": theme,
            "files": [],
            "file_id": "",
            "prompt_msg_id": msg_id,
            "status_msg_id": None,
        }
        return True

    if data.startswith("pdf_pro_mode:"):
        sub = data.split(":", 1)[1]
        await answer_callback_query(cq["id"], "", show_alert=False)
        try:
            await delete_message(chat_id, msg_id)
        except Exception:
            pass
        pdf_pro_sessions.pop(user_id, None)

        if sub == "tpdf":
            await start_text_to_pdf(chat_id, None, user_id)
            return True

        if sub == "photos":
            await mode_manager.clear_all_modes(chat_id, user_id)
            config.pdf_sessions[user_id] = []
            prompt_res = await send_message(
                chat_id,
                f"<blockquote>📄 <b>Multi-Photo PDF Mode Started</b></blockquote>\n<blockquote>Send up to <b>{MAX_PDF_PHOTOS} photos</b> at once, then tap <b>Generate PDF</b>!</blockquote>",
                parse_mode="HTML",
                reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "cancel_pdf", "style": "danger"}]]},
            )
            if prompt_res and prompt_res.get("ok"):
                pdf_ui_state[user_id] = {
                    "status_msg_id": None,
                    "prompt_msg_id": prompt_res["result"]["message_id"],
                    "last_edit_ts": 0.0,
                    "debounce_task": None,
                    "finalized": False,
                }
            return True

        if sub == "merge":
            res = await send_message(
                chat_id,
                f"<blockquote>📑 <b>Merge PDFs Mode</b></blockquote>\n<blockquote>Send 2 to {MAX_MERGE_PDFS} PDF files (each under 20MB) now!</blockquote>",
                parse_mode="HTML",
                reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "pdf_pro_cancel", "style": "danger"}]]},
            )
            pdf_pro_sessions[user_id] = {
                "mode": "awaiting_merge_pdfs",
                "files": [],
                "file_id": "",
                "prompt_msg_id": res["result"]["message_id"] if (res and res.get("ok")) else None,
                "status_msg_id": None,
            }
            return True

        if sub in ("lock", "unlock"):
            title = "🔐 <b>Lock PDF with Password</b>" if sub == "lock" else "🔓 <b>Unlock Protected PDF</b>"
            res = await send_message(
                chat_id,
                f"<blockquote>{title}</blockquote>\n<blockquote>Send the PDF file (under 20MB) now:</blockquote>",
                parse_mode="HTML",
                reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "pdf_pro_cancel", "style": "danger"}]]},
            )
            pdf_pro_sessions[user_id] = {
                "mode": "awaiting_lock_file" if sub == "lock" else "awaiting_unlock_file",
                "files": [],
                "file_id": "",
                "prompt_msg_id": res["result"]["message_id"] if (res and res.get("ok")) else None,
                "status_msg_id": None,
            }
            return True

    if data.startswith("pdf_pro_doc:"):
        sub = data.split(":", 1)[1]
        sess = pdf_pro_sessions.get(user_id)
        if not sess or not sess.get("file_id"):
            await answer_callback_query(cq["id"], "⚠️ Session expired. Send /pdf again.", show_alert=True)
            return True
        await answer_callback_query(cq["id"], "", show_alert=False)
        if sub == "merge":
            sess["mode"] = "awaiting_merge_pdfs"
            sess["status_msg_id"] = msg_id
            sess["prompt_msg_id"] = None
            await edit_message_text(
                chat_id,
                msg_id,
                f"<blockquote>📑 <b>Merge PDF Bucket (1/{MAX_MERGE_PDFS})</b></blockquote>\n<blockquote>Send more PDF files to combine with this one!</blockquote>",
                parse_mode="HTML",
                reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "pdf_pro_cancel", "style": "danger"}]]},
            )
            return True
        if sub in ("lock", "unlock"):
            sess["mode"] = "awaiting_lock_pw" if sub == "lock" else "awaiting_unlock_pw"
            sess["prompt_msg_id"] = msg_id
            title = "🔐 <b>Set PDF Password</b>" if sub == "lock" else "🔓 <b>Enter PDF Password</b>"
            desc = "Send the password you want to lock this PDF with:" if sub == "lock" else "Send the current password to unlock this PDF:"
            await edit_message_text(
                chat_id,
                msg_id,
                f"<blockquote>{title}</blockquote>\n<blockquote>{desc}</blockquote>",
                parse_mode="HTML",
                reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "pdf_pro_cancel", "style": "danger"}]]},
            )
            return True

    if data.startswith("pdf_pro_act:"):
        _, act, payload_id = data.split(":", 2)
        media_item = await database.get_media(payload_id)
        if not media_item or not media_item.get("fileId"):
            await answer_callback_query(cq["id"], "⚠️ File expired. Send it again.", show_alert=True)
            return True

        fid = media_item["fileId"]
        if act == "one":
            await answer_callback_query(cq["id"], "📄 Generating PDF...", show_alert=False)
            await _send_single_photo_pdf(chat_id, msg_id, fid)
            return True

        await mode_manager.clear_all_modes(chat_id, user_id)
        await answer_callback_query(cq["id"], "", show_alert=False)
        if act == "merge":
            res = await send_message(
                chat_id,
                f"<blockquote>📑 <b>Merge PDF Bucket (1/{MAX_MERGE_PDFS})</b></blockquote>\n<blockquote>Send more PDF files to merge with this file!</blockquote>",
                parse_mode="HTML",
                reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "pdf_pro_cancel", "style": "danger"}]]},
                reply_to_message_id=msg_id,
            )
            pdf_pro_sessions[user_id] = {
                "mode": "awaiting_merge_pdfs",
                "files": [fid],
                "file_id": fid,
                "prompt_msg_id": None,
                "status_msg_id": res["result"]["message_id"] if (res and res.get("ok")) else None,
            }
            return True

        if act in ("lock", "unlock"):
            title = "🔐 <b>Set PDF Password</b>" if act == "lock" else "🔓 <b>Enter PDF Password</b>"
            desc = "Send the password you want to lock this PDF with:" if act == "lock" else "Send the current password to unlock this PDF:"
            res = await send_message(
                chat_id,
                f"<blockquote>{title}</blockquote>\n<blockquote>{desc}</blockquote>",
                parse_mode="HTML",
                reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "pdf_pro_cancel", "style": "danger"}]]},
                reply_to_message_id=msg_id,
            )
            pdf_pro_sessions[user_id] = {
                "mode": "awaiting_lock_pw" if act == "lock" else "awaiting_unlock_pw",
                "files": [],
                "file_id": fid,
                "prompt_msg_id": res["result"]["message_id"] if (res and res.get("ok")) else None,
                "status_msg_id": None,
            }
            return True

    if data == "pdf_pro_merge_go":
        sess = pdf_pro_sessions.get(user_id)
        files = list((sess or {}).get("files", []))
        if len(files) < 2:
            await answer_callback_query(cq["id"], "⚠️ Send at least 2 PDF files to merge!", show_alert=True)
            return True
        pdf_pro_sessions.pop(user_id, None)
        await answer_callback_query(cq["id"], "📑 Merging PDFs...", show_alert=False)
        await send_chat_action(chat_id, "upload_document")

        total = len(files)
        results = [None] * total
        done = 0
        last_edit = 0.0
        sem = asyncio.Semaphore(4)

        try:
            await edit_message_text(
                chat_id,
                msg_id,
                f"<blockquote>⏳ <b>Downloading PDFs...</b></blockquote>\n<blockquote><code>{build_percent_bar(0, total)}</code> <b>0/{total}</b> (0%)</blockquote>",
                parse_mode="HTML",
            )
            last_edit = time.monotonic()
        except Exception:
            pass

        async def fetch_pdf(idx: int, fid: str):
            nonlocal done, last_edit
            async with sem:
                data_bytes = await download_tg_file_bytes(fid, max_bytes=20 * 1024 * 1024)
            results[idx] = data_bytes
            done += 1
            now = time.monotonic()
            if done == total or (now - last_edit >= 1.5):
                last_edit = now
                pct = min(85, int((done / total) * 85))
                try:
                    await edit_message_text(
                        chat_id,
                        msg_id,
                        f"<blockquote>⏳ <b>Downloading PDFs...</b></blockquote>\n<blockquote><code>{build_percent_bar(pct, 100)}</code> <b>{done}/{total}</b> ({pct}%)</blockquote>",
                        parse_mode="HTML",
                    )
                except Exception:
                    pass

        await asyncio.gather(*(fetch_pdf(i, fid) for i, fid in enumerate(files)))
        valid_pdfs = [b for b in results if b]
        if len(valid_pdfs) < 2:
            await edit_message_text(
                chat_id,
                msg_id,
                "<blockquote>❌ Could not fetch at least 2 valid PDFs.</blockquote>",
                parse_mode="HTML",
                reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
            )
            return True

        out_bytes, info_or_err = await asyncio.to_thread(_merge_pdfs_sync, valid_pdfs)
        if not out_bytes:
            await edit_message_text(
                chat_id,
                msg_id,
                f"<blockquote>❌ <b>Merge Failed:</b> {html.escape(info_or_err)}</blockquote>",
                parse_mode="HTML",
                reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
            )
            return True

        try:
            await edit_message_text(
                chat_id,
                msg_id,
                f"<blockquote>📑 <b>Merged PDF Ready</b></blockquote>\n<blockquote><code>{build_percent_bar(100, 100)}</code> <b>100%</b></blockquote>",
                parse_mode="HTML",
            )
            await asyncio.sleep(0.25)
        except Exception:
            pass

        await send_file_bytes(
            "sendDocument",
            "document",
            chat_id,
            out_bytes,
            f"{config.BOT_NAME}_Merged.pdf",
            "application/pdf",
            caption=(
                f"<blockquote>📑 <b>PDFs Merged ({len(valid_pdfs)} files)</b></blockquote>\n"
                f"<blockquote>┌─ 📄 Pages: <code>{html.escape(info_or_err)}</code>\n"
                f"└─ 📦 Size: <code>{html.escape(format_size(len(out_bytes)))}</code></blockquote>"
            ),
            reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
        )
        try:
            await delete_message(chat_id, msg_id)
        except Exception:
            pass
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
