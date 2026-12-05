import asyncio
import html
import io
import re
from urllib.parse import urljoin

from PIL import Image
import qrcode

from core import config, database
from core.telegram_api import (
    answer_callback_query,
    copy_button,
    download_tg_file_bytes,
    get_session,
    send_chat_action,
    send_file_bytes,
    send_message,
)
from security.sanitizer import is_safe_public_url

SHORTENER_DOMAINS = (
    "bit.ly",
    "tinyurl.com",
    "t.co",
    "cutt.ly",
    "is.gd",
    "rb.gy",
    "shorturl.at",
    "ow.ly",
    "rebrand.ly",
    "goo.gl",
)

UPPER = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
LOWER = "abcdefghijklmnopqrstuvwxyz"
DIGITS = "0123456789"

FONT_MAPS = {
    "Bold": (
        "𝗔𝗕𝗖𝗗𝗘𝗙𝗚𝗛𝗜𝗝𝗞𝗟𝗠𝗡𝗢𝗣𝗤𝗥𝗦𝗧𝗨𝗩𝗪𝗫𝗬𝗭",
        "𝗮𝗯𝗰𝗱𝗲𝗳𝗴𝗵𝗶𝗷𝗸𝗹𝗺𝗻𝗼𝗽𝗾𝗿𝘀𝘁𝘂𝘃𝘄𝘅𝘆𝘇",
        "𝟬𝟭𝟮𝟯𝟰𝟱𝟲𝟳𝟴𝟵",
    ),
    "Bold Serif": (
        "𝐀𝐁𝐂𝐃𝐄𝐅𝐆𝐇𝐈𝐉𝐊𝐋𝐌𝐍𝐎𝐏𝐐𝐑𝐒𝐓𝐔𝐕𝐖𝐗𝐘𝐙",
        "𝐚𝐛𝐜𝐝𝐞𝐟𝐠𝐡𝐢𝐣𝐤𝐥𝐦𝐧𝐨𝐩𝐪𝐫𝐬𝐭𝐮𝐯𝐰𝐱𝐲𝐳",
        "𝟎𝟏𝟐𝟑𝟒𝟓𝟔𝟕𝟖𝟗",
    ),
    "Italic": (
        "𝐴𝐵𝐶𝐷𝐸𝐹𝐺𝐻𝐼𝐽𝐾𝐿𝑀𝑁𝑂𝑃𝑄𝑅𝑆𝑇𝑈𝑉𝑊𝑋𝑌𝑍",
        "𝑎𝑏𝑐𝑑𝑒𝑓𝑔ℎ𝑖𝑗𝑘𝑙𝑚𝑛𝑜𝑝𝑞𝑟𝑠𝑡𝑢𝑣𝑤𝑥𝑦𝑧",
        DIGITS,
    ),
    "Bold Italic": (
        "𝑨𝑩𝑪𝑫𝑬𝑭𝑮𝑯𝑰𝑱𝑲𝑳𝑴𝑵𝑶𝑷𝑸𝑹𝑺𝑻𝑼𝑽𝑾𝑿𝒀𝒁",
        "𝒂𝒃𝒄𝒅𝒆𝒇𝒈𝒉𝒊𝒋𝒌𝒍𝒎𝒏𝒐𝒑𝒒𝒓𝒔𝒕𝒖𝒗𝒘𝒙𝒚𝒛",
        DIGITS,
    ),
    "Monospace": (
        "𝙰𝙱𝙲𝙳𝙴𝙵𝙶𝙷𝙸𝙹𝙺𝙻𝙼𝙽𝙾𝙿𝚀𝚁𝚂𝚃𝚄𝚅𝚆𝚇𝚈𝚉",
        "𝚊𝚋𝚌𝚍𝚎𝚏𝚐𝚑𝚒𝚓𝚔𝚕𝚖𝚗𝚘𝚙𝚚𝚛𝚜𝚝𝚞𝚟𝚠𝚡𝚢𝚣",
        "𝟶𝟷𝟸𝟹𝟺𝟻𝟼𝟽𝟾𝟿",
    ),
    "Double Struck": (
        "𝔸𝔹ℂ𝔻𝔼𝔽𝔾ℍ𝕀𝕁𝕂𝕃𝕄ℕ𝕆ℙℚℝ𝕊𝕋𝕌𝕍𝕎𝕏𝕐ℤ",
        "𝕒𝕓𝕔𝕕𝕖𝕗𝕘𝕙𝕚𝕛𝕜𝕝𝕞𝕟𝕠𝕡𝕢𝕣𝕤𝕥𝕦𝕧𝕨𝕩𝕪𝕫",
        "𝟘𝟙𝟚𝟛𝟜𝟝𝟞𝟟𝟠𝟡",
    ),
    "Small Caps": (
        UPPER,
        "ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘǫʀꜱᴛᴜᴠᴡxʏᴢ",
        DIGITS,
    ),
    "Circled": (
        "ⒶⒷⒸⒹⒺⒻⒼⒽⒾⒿⓀⓁⓂⓃⓄⓅⓆⓇⓈⓉⓊⓋⓌⓍⓎⓏ",
        "ⓐⓑⓒⓓⓔⓕⓖⓗⓘⓙⓚⓛⓜⓝⓞⓟⓠⓡⓢⓣⓤⓥⓦⓧⓨⓩ",
        "⓪①②③④⑤⑥⑦⑧⑨",
    ),
}

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def is_shortener_url(text: str) -> bool:
    low = text.lower()
    return any(f"://{d}/" in low or f".{d}/" in low for d in SHORTENER_DOMAINS)


def stylize_text(text: str) -> list:
    results = []
    for style_name, (u_map, l_map, d_map) in FONT_MAPS.items():
        table = str.maketrans(UPPER + LOWER + DIGITS, u_map + l_map + d_map)
        results.append((style_name, text.translate(table)))
    return results


def generate_qr_bytes(content: str) -> bytes:
    qr = qrcode.QRCode(border=2, box_size=10)
    qr.add_data(content)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#0f172a", back_color="#ffffff")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def photo_to_sticker_bytes(raw_bytes: bytes) -> bytes:
    img = Image.open(io.BytesIO(raw_bytes)).convert("RGBA")
    img.thumbnail((512, 512), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="WEBP", quality=92)
    return buf.getvalue()


def sticker_to_png_bytes(raw_bytes: bytes) -> bytes:
    img = Image.open(io.BytesIO(raw_bytes)).convert("RGBA")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


async def unshorten_url(start_url: str, max_hops: int = 10) -> dict:
    session = get_session()
    current = start_url
    hops = 0
    status_code = 0
    if session is None or not await asyncio.to_thread(is_safe_public_url, current):
        return {"final_url": current, "hops": 0, "status": 0}

    try:
        for _ in range(max_hops):
            async with session.get(
                current,
                allow_redirects=False,
                headers={"User-Agent": BROWSER_UA},
            ) as resp:
                status_code = resp.status
                loc = resp.headers.get("Location")
                if status_code in (301, 302, 303, 307, 308) and loc:
                    next_url = urljoin(current, loc)
                    if not await asyncio.to_thread(is_safe_public_url, next_url):
                        break
                    current = next_url
                    hops += 1
                else:
                    break
    except Exception:
        pass
    return {"final_url": current, "hops": hops, "status": status_code}


async def handle_qr_command(chat_id: int, msg: dict, text: str):
    msg_id = msg["message_id"]
    parts = text.split(None, 1)
    qr_text = parts[1].strip() if len(parts) > 1 else (
        (msg.get("reply_to_message", {}).get("text") or msg.get("reply_to_message", {}).get("caption") or "").strip()
    )
    if not qr_text:
        await send_message(
            chat_id,
            "<blockquote>📱 <b>QR Generator</b></blockquote>\n<blockquote>Send <code>/qr Your text or link</code> or reply <code>/qr</code> to any text message.</blockquote>",
            parse_mode="HTML",
            reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
            reply_to_message_id=msg_id,
        )
        return
    await send_chat_action(chat_id, "upload_photo")
    qr_bytes = await asyncio.to_thread(generate_qr_bytes, qr_text[:1000])
    buttons = []
    c_btn = copy_button("Copy Text", qr_text)
    if c_btn:
        buttons.append([c_btn])
    buttons.append([config.CLOSE_BUTTON])
    await send_file_bytes(
        "sendPhoto",
        "photo",
        chat_id,
        qr_bytes,
        "qr_code.png",
        "image/png",
        caption=f"<blockquote>📱 <b>QR Code Generated</b></blockquote>\n<blockquote>🔗 <code>{html.escape(qr_text[:200])}</code></blockquote>",
        reply_to_message_id=msg_id,
        reply_markup={"inline_keyboard": buttons},
    )


async def handle_sticker_command(chat_id: int, msg: dict):
    msg_id = msg["message_id"]
    target_m = msg if msg.get("photo") else (msg.get("reply_to_message") or {})
    if target_m.get("photo"):
        await send_chat_action(chat_id, "choose_sticker")
        raw = await download_tg_file_bytes(target_m["photo"][-1]["file_id"])
        if raw:
            webp_bytes = await asyncio.to_thread(photo_to_sticker_bytes, raw)
            await send_file_bytes(
                "sendSticker",
                "sticker",
                chat_id,
                webp_bytes,
                "sticker.webp",
                "image/webp",
                reply_to_message_id=msg_id,
                reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
            )
            return
    await send_message(
        chat_id,
        "<blockquote>🎭 <b>Photo to Sticker</b></blockquote>\n<blockquote>Reply <code>/sticker</code> to any photo or send a photo with caption <code>/sticker</code>!</blockquote>",
        parse_mode="HTML",
        reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
        reply_to_message_id=msg_id,
    )


async def handle_font_command(chat_id: int, msg_id: int, text: str):
    parts = text.split(None, 1)
    font_input = parts[1].strip() if len(parts) > 1 else ""
    if not font_input:
        await send_message(
            chat_id,
            "<blockquote>✨ <b>Stylish Font Generator</b></blockquote>\n<blockquote>Send <code>/font Your Name</code> to generate copyable bio fonts!</blockquote>",
            parse_mode="HTML",
            reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
            reply_to_message_id=msg_id,
        )
        return
    styled_list = stylize_text(font_input[:120])
    body = "\n".join(f"<b>{name}:</b> <code>{html.escape(val)}</code>" for name, val in styled_list)
    buttons = []
    c_btn = copy_button("Copy Bold", styled_list[0][1])
    if c_btn:
        buttons.append([c_btn])
    buttons.append([config.CLOSE_BUTTON])
    await send_message(
        chat_id,
        f"<blockquote>✨ <b>Stylish Fonts</b></blockquote>\n<blockquote>{body}</blockquote>",
        parse_mode="HTML",
        reply_markup={"inline_keyboard": buttons},
        reply_to_message_id=msg_id,
    )


async def handle_unshorten(chat_id: int, msg_id: int, text: str) -> bool:
    short_match = re.search(r"https?://[^\s]+", text)
    if not short_match:
        return False
    await send_chat_action(chat_id, "typing")
    res_u = await unshorten_url(short_match.group(0))
    final_url = res_u["final_url"]
    buttons = []
    c_btn = copy_button("Copy URL", final_url)
    if c_btn:
        buttons.append([c_btn])
    buttons.append([{"text": "🔗 Open URL", "url": final_url, "style": "primary"}])
    buttons.append([config.CLOSE_BUTTON])
    await send_message(
        chat_id,
        (
            f"<blockquote>🔗 <b>Short Link Unshortened</b></blockquote>\n"
            f"<blockquote>┌─ 🔀 Redirects: <code>{res_u['hops']}</code>\n"
            f"├─ 📡 Status: <code>{res_u['status']}</code>\n"
            f"└─ 🎯 Target:\n<code>{html.escape(final_url)}</code></blockquote>"
        ),
        parse_mode="HTML",
        reply_markup={"inline_keyboard": buttons},
        reply_to_message_id=msg_id,
    )
    return True


async def handle_st_png_callback(cq: dict, chat_id: int, msg_id: int, data: str) -> bool:
    if not data.startswith("st_png:"):
        return False
    payload_id = data.split(":", 1)[1]
    media_item = await database.get_media(payload_id)
    if not media_item or not media_item.get("fileId"):
        await answer_callback_query(cq["id"], "❌ Sticker expired", show_alert=True)
        return True
    await answer_callback_query(cq["id"], "🖼️ Converting to PNG...", show_alert=False)
    await send_chat_action(chat_id, "upload_photo")
    raw = await download_tg_file_bytes(media_item["fileId"])
    if not raw:
        await send_message(
            chat_id,
            "<blockquote>❌ Failed to fetch sticker file.</blockquote>",
            reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
            reply_to_message_id=msg_id,
        )
        return True
    try:
        png_bytes = await asyncio.to_thread(sticker_to_png_bytes, raw)
        await send_file_bytes(
            "sendDocument",
            "document",
            chat_id,
            png_bytes,
            "sticker.png",
            "image/png",
            caption="<blockquote>🖼️ <b>Converted Sticker to PNG</b></blockquote>",
            reply_to_message_id=msg_id,
            reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
        )
    except Exception:
        await send_message(
            chat_id,
            "<blockquote>⚠️ Only static image stickers can be converted to PNG.</blockquote>",
            reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
            reply_to_message_id=msg_id,
        )
    return True


async def send_tools_hub(chat_id: int, msg_id: int = None):
    kb = {
        "inline_keyboard": [
            [
                {"text": "🤖 Synva AI", "callback_data": "hub_go:ai", "style": "primary"},
                {"text": "🎙️ Synva Voice", "callback_data": "hub_go:tts", "style": "primary"},
            ],
            [
                {"text": "🌐 Translator", "callback_data": "hub_go:tr", "style": "primary"},
                {"text": "🎞️ HD GIF", "callback_data": "hub_go:gif", "style": "primary"},
            ],
            [
                {"text": "📄 Photo to PDF", "callback_data": "hub_go:pdf", "style": "success"},
                {"text": "👤 User Lookup", "callback_data": "hub_go:user", "style": "success"},
            ],
            [
                {"text": "💬 Chat Lookup", "callback_data": "hub_go:chat", "style": "success"},
                {"text": "🆔 My Profile", "callback_data": "hub_go:my", "style": "success"},
            ],
            [
                {"text": "📊 Live Stats", "callback_data": "hub_go:stat", "style": "primary"},
                {"text": "🛡️ Support", "callback_data": "hub_go:sup", "style": "primary"},
            ],
            [config.CLOSE_BUTTON],
        ]
    }
    await send_message(
        chat_id,
        config.STRINGS["tools_hub"],
        parse_mode="HTML",
        reply_markup=kb,
        reply_to_message_id=msg_id,
    )