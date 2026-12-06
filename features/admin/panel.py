import asyncio
import html
import io
import math
import os
import time

from PIL import Image

from core import config, database
from core.telegram_api import edit_message_text, format_uptime, get_session, send_message, tg_api
from features.ai.chat import ask_synva_ai
from features.ai.translator import translate_text_pro
from features.ai.voice import synthesize_voice
from features.media.downloader import search_youtube, test_tiktok_api
from features.media.tools import generate_qr_bytes
from security.crypto import make_stream_token, verify_stream_token
from security.guard import require_admin
from security.sanitizer import redact_secret


async def run_system_tests(chat_id: int, msg_id: int):
    status_res = await send_message(
        chat_id,
        "<blockquote>🧪 <b>Running Full Feature Diagnostics...</b></blockquote>",
        parse_mode="HTML",
        reply_to_message_id=msg_id,
    )
    status_id = status_res["result"]["message_id"] if (status_res and status_res.get("ok")) else None

    async def measure(coro):
        t0 = time.perf_counter()
        try:
            ok, note = await coro
            ms = round((time.perf_counter() - t0) * 1000)
            return ok, ms, note
        except Exception as exc:
            ms = round((time.perf_counter() - t0) * 1000)
            return False, ms, redact_secret(str(exc))[:35]

    async def chk_tg():
        r = await tg_api("getMe")
        return bool(r and r.get("ok")), f"@{r['result'].get('username', '')}" if r and r.get("ok") else "Failed"

    async def chk_verify():
        r = await tg_api("getChat", {"chat_id": config.VERIFY_CHANNEL})
        return bool(r and r.get("ok")), config.VERIFY_CHANNEL

    async def chk_db():
        ok, _, msg_note = await database.test_db_connection()
        return ok, msg_note

    async def chk_ai():
        r = await ask_synva_ai([{"role": "user", "content": "ping"}], "Reply with only OK.")
        return bool(r), "Online" if r else "No Key/Busy"

    async def chk_tr():
        tr, _ = await translate_text_pro("hello", "bn")
        return bool(tr), "Active" if tr else "Failed"

    async def chk_tts():
        audio, _, _ = await synthesize_voice("test", "en", 0)
        return bool(audio), "Active" if audio else "Failed"

    async def chk_yt():
        res = await search_youtube("lofi chill", limit=1)
        return bool(res), f"{len(res)} result" if res else "Blocked"

    async def chk_tiktok():
        ok, note = await test_tiktok_api()
        if not ok:
            session = get_session()
            if session:
                try:
                    async with session.get(
                        "https://www.tikwm.com/api/?url=https://www.tiktok.com/@tiktok/video/7106594312292453678",
                        headers={"User-Agent": "Mozilla/5.0"},
                    ) as r:
                        if r.status in (200, 400):
                            return True, "API Active"
                except Exception:
                    pass
        return ok, note

    async def chk_img_qr():
        def _test_img():
            qr = generate_qr_bytes("test")
            buf = io.BytesIO()
            Image.new("RGB", (32, 32), (255, 255, 255)).save(buf, format="JPEG")
            return bool(qr and buf.getvalue())

        ok = await asyncio.to_thread(_test_img)
        return ok, "Pillow + QR OK" if ok else "Failed"

    async def chk_pdf():
        def _test_pdf():
            from fpdf import FPDF
            from pypdf import PdfWriter
            import uharfbuzz

            pdf = FPDF()
            pdf.add_page()
            writer = PdfWriter()
            return bool(pdf and writer and uharfbuzz)

        ok = await asyncio.to_thread(_test_pdf)
        return ok, "Pro PDF + HarfBuzz" if ok else "Missing Libs"

    async def chk_ffmpeg():
        def _test_ff():
            import imageio_ffmpeg
            exe = imageio_ffmpeg.get_ffmpeg_exe()
            return bool(exe and os.path.exists(exe))

        ok = await asyncio.to_thread(_test_ff)
        return ok, "GIF + Audio OK" if ok else "Missing"

    async def chk_vault():
        tok = make_stream_token("sr-test", "synva_test", ttl=60)
        ok = verify_stream_token(tok, "sr-test", "synva_test")
        return ok, "HMAC Shield OK" if ok else "Failed"

    checks = await asyncio.gather(
        measure(chk_tg()),
        measure(chk_verify()),
        measure(chk_db()),
        measure(chk_ai()),
        measure(chk_tr()),
        measure(chk_tts()),
        measure(chk_yt()),
        measure(chk_tiktok()),
        measure(chk_img_qr()),
        measure(chk_pdf()),
        measure(chk_ffmpeg()),
        measure(chk_vault()),
    )

    labels = [
        "Telegram API",
        "Channel Gate",
        "Database",
        "Synva AI",
        "Translator",
        "Synva Voice",
        "YouTube Search",
        "TikTok Engine",
        "Image & QR",
        "Pro PDF Engine",
        "FFmpeg Studio",
        "Vault Security",
    ]

    lines = []
    passed = 0
    for idx, (ok, ms, note) in enumerate(checks):
        if ok:
            passed += 1
        icon = "🟢" if ok else "🔴"
        prefix = "└─" if idx == len(checks) - 1 else "├─" if idx > 0 else "┌─"
        lines.append(f"{prefix} {icon} <b>{labels[idx]}:</b> <code>{ms}ms</code> ({html.escape(str(note))})")

    report = (
        f"<blockquote>🧪 <b>System Diagnostics ({passed}/{len(checks)} Active)</b></blockquote>\n"
        f"<blockquote>" + "\n".join(lines) + "</blockquote>"
    )

    if status_id:
        await edit_message_text(
            chat_id,
            status_id,
            report,
            parse_mode="HTML",
            reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
        )
    else:
        await send_message(
            chat_id,
            report,
            parse_mode="HTML",
            reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
            reply_to_message_id=msg_id,
        )


async def handle_testapi_command(chat_id: int, msg_id: int, user_id: int):
    if not await require_admin(chat_id, user_id, msg_id):
        return
    await run_system_tests(chat_id, msg_id)


async def handle_admin_command(chat_id: int, msg_id: int, user_id: int):
    if not await require_admin(chat_id, user_id, msg_id):
        return
    db_ok, db_ms, _ = await database.test_db_connection()
    db_line = f"🟢 Connected (<code>{db_ms}ms</code>)" if db_ok else "🔴 Disconnected"
    saved_only = sum(1 for uid in config.user_id_cache if uid not in config.active_users)
    await send_message(
        chat_id,
        (
            f"<blockquote>🛡️ <b>{config.BOT_NAME} • Admin Panel</b></blockquote>\n"
            f"<blockquote>┌─ 🗄️ Database: {db_line}\n"
            f"├─ 👥 Registered Users: <code>{len(config.active_users)}</code>\n"
            f"├─ 🗂️ Saved Profiles: <code>{saved_only}</code>\n"
            f"├─ 🏷️ Indexed Handles: <code>{len(config.username_cache)}</code>\n"
            f"├─ 📨 Requests: <code>{config.bot_stats['requests']}</code>\n"
            f"├─ 🔍 YT Searches: <code>{config.bot_stats['yt_searches']}</code>\n"
            f"└─ 🎬 Downloads: <code>{config.bot_stats['tiktok_downloads']}</code></blockquote>\n"
            f"<blockquote>📣 <b>Tools:</b> <code>/broadcast</code> • <code>/testapi</code></blockquote>"
        ),
        parse_mode="HTML",
        reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
        reply_to_message_id=msg_id,
    )


async def handle_broadcast_command(chat_id: int, msg_id: int, user_id: int, msg: dict, text: str):
    if not await require_admin(chat_id, user_id, msg_id):
        return
    b_text = text.split(None, 1)[1] if len(text.split(None, 1)) > 1 else ""
    reply_m = msg.get("reply_to_message")
    if not b_text and not reply_m:
        await send_message(
            chat_id,
            "<blockquote>⚠️ Reply to a message or send <code>/broadcast Your message</code></blockquote>",
            parse_mode="HTML",
            reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
            reply_to_message_id=msg_id,
        )
        return

    targets = list(config.active_users)
    sent_count = 0
    fail_count = 0
    status_res = await send_message(
        chat_id,
        f"<blockquote>📣 <b>Broadcasting to {len(targets)} users...</b></blockquote>",
        parse_mode="HTML",
        reply_to_message_id=msg_id,
    )
    s_id = status_res["result"]["message_id"] if (status_res and status_res.get("ok")) else None

    for uid in targets:
        if reply_m:
            r = await tg_api(
                "copyMessage",
                {
                    "chat_id": uid,
                    "from_chat_id": chat_id,
                    "message_id": reply_m["message_id"],
                },
            )
        else:
            r = await send_message(uid, b_text, parse_mode="HTML")
        if r and r.get("ok"):
            sent_count += 1
        else:
            fail_count += 1
        await asyncio.sleep(0.05)

    report = (
        f"<blockquote>✅ <b>Broadcast Complete</b></blockquote>\n"
        f"<blockquote>┌─ 📤 Delivered: <code>{sent_count}</code>\n"
        f"└─ ❌ Failed: <code>{fail_count}</code></blockquote>"
    )
    if s_id:
        await edit_message_text(chat_id, s_id, report, parse_mode="HTML", reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]})
    else:
        await send_message(chat_id, report, parse_mode="HTML", reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]}, reply_to_message_id=msg_id)


async def handle_stat_command(chat_id: int, msg_id: int):
    t0 = time.perf_counter()
    await tg_api("getMe")
    latency = round((time.perf_counter() - t0) * 1000)
    effective_count = math.ceil(len(config.media_store) / 2)
    uptime_str = format_uptime(time.time() - config.bot_stats["start_time"])
    await send_message(
        chat_id,
        config.STRINGS["stat"](
            effective_count,
            latency,
            uptime_str,
            config.bot_stats["requests"],
            config.bot_stats["tiktok_downloads"],
            len(config.active_users),
        ),
        parse_mode="HTML",
        reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
        reply_to_message_id=msg_id,
    )


async def handle_sup_command(chat_id: int, msg_id: int):
    await send_message(
        chat_id,
        (
            f"<blockquote>🛡️ <b>{config.BOT_NAME} • Support</b></blockquote>\n"
            f"<blockquote> · Need help, found a bug, or want a new feature?\n"
            f" · Contact developer: <b>@srshihab69</b></blockquote>"
        ),
        parse_mode="HTML",
        reply_markup={
            "inline_keyboard": [
                [{"text": "👨‍💻 Developer", "url": "https://t.me/srshihab69", "style": "primary"}],
                [{"text": "📢 Backup Channel", "url": "https://t.me/sr_premiumApp", "style": "success"}],
                [config.CLOSE_BUTTON],
            ]
        },
        reply_to_message_id=msg_id,
    )
