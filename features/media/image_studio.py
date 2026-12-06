import asyncio
import html
import io
import os
import secrets
import textwrap

from PIL import Image, ImageDraw, ImageFont, ImageOps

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

img_sessions = {}
img_file_cache = {}

_FONT_CACHE_DIR = "/tmp/synva_fonts"
_BN_FONT_URL = "https://github.com/googlefonts/noto-fonts/raw/main/hinted/ttf/NotoSansBengali/NotoSansBengali-Regular.ttf"
_EN_FONT_URL = "https://github.com/googlefonts/noto-fonts/raw/main/hinted/ttf/NotoSans/NotoSans-Regular.ttf"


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


def _make_thumb_bytes(img: Image.Image) -> bytes:
    thumb = _to_rgb_clean(img)
    thumb.thumbnail((320, 320), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    thumb.save(buf, format="JPEG", quality=82, optimize=True)
    return buf.getvalue()


def _save_jpeg_bytes(rgb: Image.Image, quality: int, progressive: bool = False) -> bytes:
    buf = io.BytesIO()
    rgb.save(buf, format="JPEG", quality=quality, optimize=True, progressive=progressive)
    return buf.getvalue()


def _auto_optimize_sync(raw_bytes: bytes) -> tuple:
    orig_img = Image.open(io.BytesIO(raw_bytes))
    orig_fmt = (orig_img.format or "JPEG").upper()
    thumb = _make_thumb_bytes(orig_img)
    has_alpha = orig_img.mode in ("RGBA", "LA") or (orig_img.mode == "P" and "transparency" in orig_img.info)

    if orig_fmt == "PNG" and has_alpha:
        rgba = ImageOps.exif_transpose(orig_img).convert("RGBA")
        buf = io.BytesIO()
        rgba.save(buf, format="PNG", optimize=True, compress_level=9)
        out = buf.getvalue()
        if len(out) < len(raw_bytes):
            return out, "synva_optimized.png", "image/png", thumb
        return raw_bytes, "synva_optimized.png", "image/png", thumb

    rgb = _to_rgb_clean(orig_img)
    best = _save_jpeg_bytes(rgb, 88, progressive=True)
    if len(best) >= len(raw_bytes):
        alt = _save_jpeg_bytes(rgb, 84, progressive=True)
        if len(alt) < len(best):
            best = alt
    return best, "synva_optimized.jpg", "image/jpeg", thumb


def _compress_to_target_kb_sync(raw_bytes: bytes, target_kb: int) -> tuple:
    target_bytes = max(10, int(target_kb)) * 1024
    orig = Image.open(io.BytesIO(raw_bytes))
    thumb = _make_thumb_bytes(orig)
    rgb = _to_rgb_clean(orig)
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
                return best_fit, thumb

        w, h = work.size
        if max(w, h) <= 120:
            return smallest, thumb
        new_w = max(80, int(w * 0.80))
        new_h = max(80, int(h * 0.80))
        work = work.resize((new_w, new_h), Image.Resampling.LANCZOS)

    return _save_jpeg_bytes(work, 15), thumb


def _convert_format_sync(raw_bytes: bytes, fmt: str) -> tuple:
    img = ImageOps.exif_transpose(Image.open(io.BytesIO(raw_bytes)))
    thumb = _make_thumb_bytes(img)
    buf = io.BytesIO()
    f_low = fmt.lower()
    if f_low == "jpg":
        rgb = _to_rgb_clean(img)
        rgb.save(buf, format="JPEG", quality=94, optimize=True)
        return buf.getvalue(), "synva_image.jpg", "image/jpeg", "JPG", thumb
    if f_low == "png":
        rgba = img.convert("RGBA")
        rgba.save(buf, format="PNG", optimize=True)
        return buf.getvalue(), "synva_image.png", "image/png", "PNG", thumb
    rgba = img.convert("RGBA")
    rgba.save(buf, format="WEBP", quality=92)
    return buf.getvalue(), "synva_image.webp", "image/webp", "WebP", thumb


def _needs_complex_shaping(text: str) -> bool:
    for ch in text:
        code = ord(ch)
        if 0x0900 <= code <= 0x0DFF or 0x0600 <= code <= 0x06FF:
            return True
    return False


def _clean_card_text(text: str) -> str:
    return "".join(ch for ch in text if ord(ch) <= 0xFFFF)


def _render_text_card_sync(text: str, style: str, bn_font: str, en_font: str) -> bytes:
    cleaned = _clean_card_text(text.strip())[:1800]
    if not cleaned:
        cleaned = "Synva Studio"

    use_complex = _needs_complex_shaping(cleaned)
    rendered_fg = None

    if use_complex and (bn_font or en_font):
        try:
            from fpdf import FPDF
            import pypdfium2 as pdfium

            pdf = FPDF(unit="pt", format=(540, 680))
            pdf.set_auto_page_break(auto=False)
            pdf.add_page()
            pdf.set_text_shaping(True)

            if style == "code":
                bg_rgb = (15, 23, 42)
                fg_rgb = (226, 232, 240)
            elif style == "note":
                bg_rgb = (254, 249, 239)
                fg_rgb = (30, 41, 59)
            else:
                bg_rgb = (24, 24, 48)
                fg_rgb = (248, 250, 252)

            pdf.set_fill_color(*bg_rgb)
            pdf.rect(0, 0, 540, 680, style="F")

            font_file = bn_font if bn_font else en_font
            pdf.add_font("CardFont", fname=font_file)
            if en_font and bn_font and en_font != bn_font:
                pdf.add_font("CardEn", fname=en_font)
                pdf.set_fallback_fonts(["CardEn"])

            char_len = len(cleaned)
            fsize = 20 if char_len < 120 else (16 if char_len < 360 else (13 if char_len < 800 else 11))
            line_h = fsize * 1.55
            pdf.set_font("CardFont", size=fsize)
            pdf.set_text_color(*fg_rgb)
            pdf.set_xy(36, 56 if style == "code" else 48)
            pdf.multi_cell(468, line_h, cleaned, align="L" if style in ("code", "note") else "C")

            pdf_bytes = bytes(pdf.output())
            doc = pdfium.PdfDocument(pdf_bytes)
            page = doc[0]
            bitmap = page.render(scale=2.0)
            rendered_fg = bitmap.to_pil().convert("RGB")
            doc.close()
        except Exception:
            rendered_fg = None

    if rendered_fg is None:
        w, h = 1080, 1360
        if style == "code":
            bg_top, bg_bot, fg_col = (15, 23, 42), (30, 41, 59), (226, 232, 240)
        elif style == "note":
            bg_top, bg_bot, fg_col = (254, 249, 239), (245, 238, 220), (30, 41, 59)
        else:
            bg_top, bg_bot, fg_col = (24, 24, 54), (49, 46, 129), (248, 250, 252)

        rendered_fg = Image.new("RGB", (w, h), bg_top)
        draw = ImageDraw.Draw(rendered_fg)
        for y in range(h):
            ratio = y / h
            r = int(bg_top[0] + (bg_bot[0] - bg_top[0]) * ratio)
            g = int(bg_top[1] + (bg_bot[1] - bg_top[1]) * ratio)
            b = int(bg_top[2] + (bg_bot[2] - bg_top[2]) * ratio)
            draw.line([(0, y), (w, y)], fill=(r, g, b))

        char_len = len(cleaned)
        fsize = 44 if char_len < 100 else (34 if char_len < 300 else (26 if char_len < 750 else 22))
        font_path = en_font or "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
        try:
            font = ImageFont.truetype(font_path, fsize)
        except Exception:
            font = ImageFont.load_default()

        wrap_cols = max(22, int(920 / max(10, fsize * 0.56)))
        wrapped_lines = []
        for para in cleaned.splitlines():
            if not para.strip():
                wrapped_lines.append("")
            else:
                wrapped_lines.extend(textwrap.wrap(para, width=wrap_cols))

        line_h = int(fsize * 1.48)
        max_lines = max(1, int((h - 200) / line_h))
        wrapped_lines = wrapped_lines[:max_lines]
        total_h = len(wrapped_lines) * line_h
        start_y = max(120, (h - total_h) // 2) if style == "quote" else 130

        for idx, ln in enumerate(wrapped_lines):
            y_pos = start_y + idx * line_h
            if style == "quote":
                bbox = draw.textbbox((0, 0), ln, font=font)
                lw = bbox[2] - bbox[0]
                draw.text(((w - lw) // 2, y_pos), ln, fill=fg_col, font=font)
            else:
                draw.text((80, y_pos), ln, fill=fg_col, font=font)

    draw = ImageDraw.Draw(rendered_fg)
    w, h = rendered_fg.size
    if style == "code":
        draw.ellipse((44, 34, 64, 54), fill=(239, 68, 68))
        draw.ellipse((74, 34, 94, 54), fill=(234, 179, 8))
        draw.ellipse((104, 34, 124, 54), fill=(34, 197, 94))

    footer_txt = f"Powered by {config.BOT_NAME}"
    try:
        ffont = ImageFont.truetype(en_font or "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 22)
    except Exception:
        ffont = ImageFont.load_default()
    fbbox = draw.textbbox((0, 0), footer_txt, font=ffont)
    fw = fbbox[2] - fbbox[0]
    fcol = (148, 163, 184) if style != "note" else (100, 116, 139)
    draw.text(((w - fw) // 2, h - 50), footer_txt, fill=fcol, font=ffont)

    out = io.BytesIO()
    rendered_fg.save(out, format="PNG", optimize=True)
    return out.getvalue()


def _studio_markup(key: str, from_menu: bool = True) -> dict:
    p = "img_do" if from_menu else "img_act"
    return {
        "inline_keyboard": [
            [{"text": "⚡ Auto Optimize", "callback_data": f"{p}:auto:{key}", "style": "success"}],
            [{"text": "✏️ Custom KB", "callback_data": f"img_kb_ask:{key}", "style": "primary"}],
            [
                {"text": "🖼️ JPG", "callback_data": f"{p}:jpg:{key}", "style": "primary"},
                {"text": "🖼️ PNG", "callback_data": f"{p}:png:{key}", "style": "primary"},
                {"text": "🖼️ WebP", "callback_data": f"{p}:webp:{key}", "style": "primary"},
            ],
            [{"text": "❌ Cancel", "callback_data": "img_cancel", "style": "danger"}],
        ]
    }


def _studio_text() -> str:
    return (
        f"<blockquote>🖼️ <b>{config.BOT_NAME} • Image Studio</b></blockquote>\n"
        f"<blockquote>Choose Auto Optimize (keeps crisp HD quality), Custom KB, or Format Converter below:</blockquote>"
    )


async def start_image_studio(chat_id: int, msg_id: int, user_id: int):
    await mode_manager.clear_all_modes(chat_id, user_id)
    res = await send_message(
        chat_id,
        (
            f"<blockquote>🖼️ <b>{config.BOT_NAME} • Image Studio</b></blockquote>\n"
            f"<blockquote>Send any photo or WebP/PNG/JPG file to Auto Optimize, Custom KB, or Convert Format — or tap <b>Text → Pic</b> below!</blockquote>"
        ),
        parse_mode="HTML",
        reply_markup={
            "inline_keyboard": [
                [{"text": "🎨 Text → Pic", "callback_data": "img_tpic_open", "style": "success"}],
                [{"text": "❌ Cancel", "callback_data": "img_cancel", "style": "danger"}],
            ]
        },
        reply_to_message_id=msg_id,
    )
    img_sessions[user_id] = {
        "mode": "awaiting_photo",
        "key": "",
        "style": "quote",
        "prompt_msg_id": res["result"]["message_id"] if (res and res.get("ok")) else None,
    }


async def start_text_to_pic(chat_id: int, msg_id: int, user_id: int, prefill_text: str = ""):
    await mode_manager.clear_all_modes(chat_id, user_id)
    res = await send_message(
        chat_id,
        (
            f"<blockquote>🎨 <b>{config.BOT_NAME} • Text to Pic</b></blockquote>\n"
            f"<blockquote>Select a visual card template for your text or code below:</blockquote>"
        ),
        parse_mode="HTML",
        reply_markup={
            "inline_keyboard": [
                [
                    {"text": "✨ Quote", "callback_data": "img_tpic_st:quote", "style": "success"},
                    {"text": "💻 Code", "callback_data": "img_tpic_st:code", "style": "primary"},
                ],
                [{"text": "📝 Clean Note", "callback_data": "img_tpic_st:note", "style": "primary"}],
                [{"text": "❌ Cancel", "callback_data": "img_cancel", "style": "danger"}],
            ]
        },
        reply_to_message_id=msg_id,
    )
    img_sessions[user_id] = {
        "mode": "awaiting_tpic_style",
        "pending_text": prefill_text[:1800],
        "style": "quote",
        "prompt_msg_id": res["result"]["message_id"] if (res and res.get("ok")) else None,
    }


async def _run_tpic_render(chat_id: int, msg_id: int, text: str, style: str, reuse_msg_id: int = None):
    init_html = f"<blockquote>🎨 <b>Creating Card...</b></blockquote>\n<blockquote><code>⠋</code> <code>{_make_bar(30)}</code> <b>30%</b></blockquote>"
    if reuse_msg_id:
        prog_id = reuse_msg_id
        try:
            await edit_message_text(chat_id, prog_id, init_html, parse_mode="HTML")
        except Exception:
            prog_id = None
    else:
        res = await send_message(chat_id, init_html, parse_mode="HTML", reply_to_message_id=msg_id)
        prog_id = res["result"]["message_id"] if (res and res.get("ok")) else None

    await send_chat_action(chat_id, "upload_photo")
    bn_font, en_font = await _ensure_fonts()
    png_bytes = await asyncio.to_thread(_render_text_card_sync, text, style, bn_font, en_font)

    if prog_id:
        try:
            await edit_message_text(
                chat_id,
                prog_id,
                f"<blockquote>🎨 <b>Card Ready</b></blockquote>\n<blockquote><code>✓</code> <code>{_make_bar(100)}</code> <b>100%</b></blockquote>",
                parse_mode="HTML",
            )
            await asyncio.sleep(0.25)
            await delete_message(chat_id, prog_id)
        except Exception:
            pass

    await send_file_bytes(
        "sendPhoto",
        "photo",
        chat_id,
        png_bytes,
        "synva_card.png",
        "image/png",
        caption=f"<blockquote>🎨 <b>Text Card Ready</b> • <i>{config.BOT_NAME}</i></blockquote>",
        reply_to_message_id=None if reuse_msg_id else msg_id,
        reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
    )


async def _process_auto_optimize(chat_id: int, msg_id: int, file_id: str, reuse_msg_id: int = None):
    init_html = f"<blockquote>⚡ <b>Auto Optimizing...</b></blockquote>\n<blockquote><code>⠋</code> <code>{_make_bar(30)}</code> <b>30%</b></blockquote>"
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
    raw = await download_tg_file_bytes(file_id, max_bytes=20 * 1024 * 1024)
    if not raw:
        if prog_id:
            await edit_message_text(chat_id, prog_id, "<blockquote>❌ Failed to download image (max 20MB).</blockquote>", parse_mode="HTML", reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]})
        return

    out_bytes, out_name, out_mime, thumb = await asyncio.to_thread(_auto_optimize_sync, raw)
    orig_sz = len(raw)
    new_sz = len(out_bytes)
    saved_pct = max(0, round(((orig_sz - new_sz) / max(orig_sz, 1)) * 100))

    if prog_id:
        try:
            await edit_message_text(
                chat_id,
                prog_id,
                f"<blockquote>⚡ <b>Optimized Image Ready</b></blockquote>\n<blockquote><code>✓</code> <code>{_make_bar(100)}</code> <b>100%</b></blockquote>",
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
            f"<blockquote>⚡ <b>Auto Optimized (HD Quality)</b></blockquote>\n"
            f"<blockquote>┌─ 📥 Original: <code>{html.escape(format_size(orig_sz))}</code>\n"
            f"├─ 📦 Optimized: <code>{html.escape(format_size(new_sz))}</code>\n"
            f"└─ 📉 Reduced: <code>{saved_pct}%</code></blockquote>"
        ),
        reply_to_message_id=None if reuse_msg_id else msg_id,
        reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
        thumbnail_bytes=thumb,
    )


async def _process_compress(chat_id: int, msg_id: int, file_id: str, target_kb: int, reply_to_id: int = None, reuse_msg_id: int = None):
    init_html = f"<blockquote>🗜️ <b>Compressing to {target_kb} KB...</b></blockquote>\n<blockquote><code>⠋</code> <code>{_make_bar(30)}</code> <b>30%</b></blockquote>"
    if reuse_msg_id:
        prog_id = reuse_msg_id
        try:
            await edit_message_text(chat_id, prog_id, init_html, parse_mode="HTML")
        except Exception:
            prog_id = None
    else:
        prog_res = await send_message(chat_id, init_html, parse_mode="HTML", reply_to_message_id=reply_to_id or msg_id)
        prog_id = prog_res["result"]["message_id"] if (prog_res and prog_res.get("ok")) else None

    await send_chat_action(chat_id, "upload_document")
    raw = await download_tg_file_bytes(file_id, max_bytes=20 * 1024 * 1024)
    if not raw:
        if prog_id:
            await edit_message_text(chat_id, prog_id, "<blockquote>❌ Failed to download image (max 20MB).</blockquote>", parse_mode="HTML", reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]})
        return

    out_bytes, thumb = await asyncio.to_thread(_compress_to_target_kb_sync, raw, target_kb)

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
        reply_to_message_id=None if reuse_msg_id else (reply_to_id or msg_id),
        reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
        thumbnail_bytes=thumb,
    )


async def _process_convert(chat_id: int, msg_id: int, file_id: str, fmt: str, reuse_msg_id: int = None):
    init_html = f"<blockquote>🖼️ <b>Converting to {html.escape(fmt.upper())}...</b></blockquote>\n<blockquote><code>⠋</code> <code>{_make_bar(35)}</code> <b>35%</b></blockquote>"
    if reuse_msg_id:
        prog_id = reuse_msg_id
        try:
            await edit_message_text(chat_id, prog_id, init_html, parse_mode="HTML")
        except Exception:
            prog_id = None
    else:
        prog_res = await send_message(chat_id, init_html, parse_mode="HTML", reply_to_message_id=msg_id)
        prog_id = prog_res["result"]["message_id"] if (prog_res and prog_res.get("ok")) else None

    await send_chat_action(chat_id, "upload_photo" if fmt == "jpg" else "upload_document")
    raw = await download_tg_file_bytes(file_id, max_bytes=20 * 1024 * 1024)
    if not raw:
        if prog_id:
            await edit_message_text(chat_id, prog_id, "<blockquote>❌ Failed to fetch image.</blockquote>", parse_mode="HTML", reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]})
        return

    out_bytes, out_name, out_mime, out_lbl, thumb = await asyncio.to_thread(_convert_format_sync, raw, fmt)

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

    if fmt == "jpg":
        await send_file_bytes(
            "sendPhoto",
            "photo",
            chat_id,
            out_bytes,
            out_name,
            out_mime,
            caption=(
                f"<blockquote>🖼️ <b>Converted to {html.escape(out_lbl)} (Gallery Ready)</b></blockquote>\n"
                f"<blockquote>📦 Size: <code>{html.escape(format_size(len(out_bytes)))}</code></blockquote>"
            ),
            reply_to_message_id=None if reuse_msg_id else msg_id,
            reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
        )
        return

    note = "\n<i>💡 Tip: Convert to JPG for direct Phone Gallery saving.</i>" if fmt == "webp" else ""
    await send_file_bytes(
        "sendDocument",
        "document",
        chat_id,
        out_bytes,
        out_name,
        out_mime,
        caption=(
            f"<blockquote>🖼️ <b>Converted to {html.escape(out_lbl)}</b></blockquote>\n"
            f"<blockquote>📦 Size: <code>{html.escape(format_size(len(out_bytes)))}</code>{note}</blockquote>"
        ),
        reply_to_message_id=None if reuse_msg_id else msg_id,
        reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
        thumbnail_bytes=thumb,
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

    if data == "img_tpic_open":
        await answer_callback_query(cq["id"], "", show_alert=False)
        try:
            await delete_message(chat_id, msg_id)
        except Exception:
            pass
        await start_text_to_pic(chat_id, None, user_id)
        return True

    if data.startswith("img_tpic_st:"):
        style = data.split(":", 1)[1]
        sess = img_sessions.get(user_id) or {}
        pending = sess.get("pending_text") or ""
        await answer_callback_query(cq["id"], f"✅ {style.title()}", show_alert=False)
        if pending:
            img_sessions.pop(user_id, None)
            await _run_tpic_render(chat_id, msg_id, pending, style, reuse_msg_id=msg_id)
            return True
        await edit_message_text(
            chat_id,
            msg_id,
            f"<blockquote>🎨 <b>Template Selected: {html.escape(style.title())}</b></blockquote>\n<blockquote>✍️ Send your text or code now to create your image card!</blockquote>",
            parse_mode="HTML",
            reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "img_cancel", "style": "danger"}]]},
        )
        img_sessions[user_id] = {"mode": "awaiting_tpic_text", "style": style, "prompt_msg_id": msg_id}
        return True

    if data.startswith("img_menu:"):
        key = data.split(":", 1)[1]
        fid = await _resolve_file_id(key)
        if not fid:
            await answer_callback_query(cq["id"], "⚠️ Image expired. Send the photo again.", show_alert=True)
            return True
        await answer_callback_query(cq["id"], "", show_alert=False)
        await send_message(chat_id, _studio_text(), parse_mode="HTML", reply_markup=_studio_markup(key, from_menu=True), reply_to_message_id=msg_id)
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

    if data.startswith("img_do:") or data.startswith("img_act:"):
        prefix, act, key = data.split(":", 2)
        fid = await _resolve_file_id(key)
        if not fid:
            await answer_callback_query(cq["id"], "⚠️ Image expired. Send the photo again.", show_alert=True)
            return True
        reuse_id = msg_id if prefix == "img_do" else None
        if act == "auto":
            await answer_callback_query(cq["id"], "⚡ Optimizing...", show_alert=False)
            await _process_auto_optimize(chat_id, msg_id, fid, reuse_msg_id=reuse_id)
        elif act in ("jpg", "png", "webp"):
            await answer_callback_query(cq["id"], f"🖼️ Converting to {act.upper()}...", show_alert=False)
            await _process_convert(chat_id, msg_id, fid, act, reuse_msg_id=reuse_id)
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
        elif msg.get("sticker") and not (msg["sticker"].get("is_animated") or msg["sticker"].get("is_video")):
            fid = msg["sticker"]["file_id"]
        if not fid:
            return False

        if sess.get("prompt_msg_id"):
            try:
                await delete_message(chat_id, sess["prompt_msg_id"])
            except Exception:
                pass
        img_sessions.pop(user_id, None)
        key = _cache_image_ref(fid)
        await send_message(chat_id, _studio_text(), parse_mode="HTML", reply_markup=_studio_markup(key, from_menu=True), reply_to_message_id=msg_id)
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

    if mode == "awaiting_tpic_text" and text:
        style = sess.get("style") or "quote"
        if sess.get("prompt_msg_id"):
            try:
                await delete_message(chat_id, sess["prompt_msg_id"])
            except Exception:
                pass
        img_sessions.pop(user_id, None)
        await _run_tpic_render(chat_id, msg_id, text, style)
        return True

    return False
