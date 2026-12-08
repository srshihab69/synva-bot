import asyncio
import logging
import re

from core import config, database, mode_manager
from core.telegram_api import answer_callback_query, delete_message, edit_message_text, send_message
from features.admin import panel as admin_panel
from features.ai import chat as ai_chat
from features.ai import gif as ai_gif
from features.ai import translator as ai_tr
from features.ai import voice as ai_voice
from features.inspector import lookup as inspector
from features.media import audio_studio, downloader, image_studio, pdf_maker, tools
from features.vault import manager as vault_mgr
from security import guard
from security.sanitizer import redact_secret

logger = logging.getLogger("synva")


async def _handle_hub_callback(cq: dict, chat_id: int, msg_id: int, chat_type: str, user: dict, user_id: int, data: str) -> bool:
    if data.startswith("hub_page:"):
        page_str = data.split(":", 1)[1]
        page = int(page_str) if page_str.isdigit() else 0
        await answer_callback_query(cq["id"], "", show_alert=False)
        text, kb = config.get_hub_page(page, user.get("first_name", "User"))
        await edit_message_text(chat_id, msg_id, text, parse_mode="HTML", reply_markup=kb)
        return True

    if not data.startswith("hub_go:"):
        return False

    action = data.split(":", 1)[1]
    if not await guard.verify_membership(user_id):
        await answer_callback_query(cq["id"], "❌ Join our channel first!", show_alert=True)
        await guard.require_verification(chat_id, user_id, reply_to_message_id=msg_id)
        return True

    await answer_callback_query(cq["id"], "", show_alert=False)
    if action == "my":
        await inspector.handle_my_command(chat_id, msg_id, user)
    elif action == "ai":
        await ai_chat.start_ai_chat(chat_id, msg_id, user_id)
    elif action == "tts":
        await ai_voice.start_tts_studio(chat_id, msg_id, user_id)
    elif action == "tr":
        await ai_tr.start_tr_studio(chat_id, msg_id, user_id)
    elif action == "gif":
        await ai_gif.start_gif_studio(chat_id, msg_id, user_id)
    elif action == "pdf":
        await pdf_maker.start_pdf_mode(chat_id, msg_id, user_id)
    elif action == "img":
        await image_studio.start_image_studio(chat_id, msg_id, user_id)
    elif action == "av":
        await audio_studio.start_audio_studio(chat_id, msg_id, user_id)
    elif action == "tpdf":
        await pdf_maker.start_text_to_pdf(chat_id, msg_id, user_id)
    elif action == "tpic":
        await image_studio.start_text_to_pic(chat_id, msg_id, user_id)
    elif action == "yt":
        await downloader.handle_yt_command(chat_id, msg_id, "")
    elif action == "dl":
        await send_message(
            chat_id,
            "<blockquote>📥 <b>Social Video Downloader</b></blockquote>\n<blockquote>Send <code>/dl &lt;video_url&gt;</code> or paste any TikTok, Instagram, Facebook, X, or YouTube link directly!</blockquote>",
            parse_mode="HTML",
            reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
            reply_to_message_id=msg_id,
        )
    elif action == "tiktok":
        await send_message(
            chat_id,
            "<blockquote>🎵 Send me a TikTok video or slideshow link 🔗</blockquote>",
            parse_mode="HTML",
            reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
            reply_to_message_id=msg_id,
        )
    elif action == "sticker":
        await tools.handle_sticker_command(chat_id, {"message_id": msg_id})
    elif action == "qr":
        await tools.handle_qr_command(chat_id, {"message_id": msg_id}, "/qr")
    elif action == "font":
        await tools.handle_font_command(chat_id, msg_id, "/font")
    elif action == "tools":
        await tools.send_tools_hub(chat_id, msg_id)
    elif action == "help":
        await send_message(
            chat_id,
            config.STRINGS["help"],
            parse_mode="HTML",
            reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
            reply_to_message_id=msg_id,
        )
    elif action == "user":
        await inspector.handle_user_command(chat_id, msg_id, chat_type)
    elif action == "chat":
        await inspector.handle_chat_command(chat_id, msg_id, chat_type)
    elif action == "info":
        await send_message(
            chat_id,
            "<blockquote>🔎 <b>Message Inspector</b></blockquote>\n<blockquote>Reply <code>/info</code> to any message to inspect sender &amp; forward origin!</blockquote>",
            parse_mode="HTML",
            reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
            reply_to_message_id=msg_id,
        )
    elif action == "id":
        await send_message(
            chat_id,
            config.STRINGS["id_err"],
            parse_mode="HTML",
            reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
            reply_to_message_id=msg_id,
        )
    elif action == "json":
        await send_message(
            chat_id,
            "<blockquote>🧩 <b>Raw JSON Inspector</b></blockquote>\n<blockquote>Reply <code>/json</code> to any message to view its raw Telegram JSON!</blockquote>",
            parse_mode="HTML",
            reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
            reply_to_message_id=msg_id,
        )
    elif action == "srmeta":
        await send_message(
            chat_id,
            "<blockquote>🔗 <b>Vault Link Lookup</b></blockquote>\n<blockquote>Send <code>/srmeta &lt;link_id&gt;</code> or paste any direct/share link in chat!</blockquote>",
            parse_mode="HTML",
            reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
            reply_to_message_id=msg_id,
        )
    elif action == "stat":
        await admin_panel.handle_stat_command(chat_id, msg_id)
    elif action == "sup":
        await admin_panel.handle_sup_command(chat_id, msg_id)
    return True


async def process_update(update: dict, host_url: str):
    try:
        if "inline_query" in update:
            iq = update["inline_query"]
            if iq.get("from", {}).get("id"):
                asyncio.create_task(database.save_registered_user(iq["from"]))
            await inspector.handle_inline_query(iq)
            return

        if "callback_query" in update:
            cq = update["callback_query"]
            cq_msg = cq.get("message", {})
            chat_id = cq_msg.get("chat", {}).get("id")
            chat_type = cq_msg.get("chat", {}).get("type", "private")
            msg_id = cq_msg.get("message_id")
            user = cq.get("from", {})
            user_id = user.get("id")
            data = cq.get("data", "")

            if user_id:
                asyncio.create_task(database.save_registered_user(user))

            if data == "close_msg" and chat_id:
                await answer_callback_query(cq["id"], "", show_alert=False)
                await delete_message(chat_id, msg_id)
                return

            if user_id and data != "check_subscription":
                allowed, wait_sec = guard.check_rate_limit(user_id)
                if not allowed:
                    await answer_callback_query(cq["id"], f"⏳ Slow down ({wait_sec}s)", show_alert=False)
                    return

            if (data.startswith("hub_page:") or data.startswith("hub_go:")) and chat_id and user_id:
                if await _handle_hub_callback(cq, chat_id, msg_id, chat_type, user, user_id, data):
                    return

            if data.startswith("vault_") and chat_id and user_id:
                if await vault_mgr.handle_callback(cq, chat_id, msg_id, user_id, data, host_url):
                    return

            if data.startswith("ais_ai_") and chat_id and user_id:
                if await ai_chat.handle_callback(cq, chat_id, msg_id, user_id, data):
                    return

            if data.startswith("ais_tts_") and chat_id and user_id:
                if await ai_voice.handle_callback(cq, chat_id, msg_id, user_id, data):
                    return

            if data.startswith("ais_tr_") and chat_id and user_id:
                if await ai_tr.handle_callback(cq, chat_id, msg_id, user_id, data):
                    return

            if data.startswith("ais_gif_") and chat_id and user_id:
                if await ai_gif.handle_callback(cq, chat_id, msg_id, user_id, data):
                    return

            if data.startswith("gif_act:") and chat_id and user_id:
                payload_id = data.split(":", 1)[1]
                media_item = await database.get_media(payload_id)
                if not media_item or not media_item.get("fileId"):
                    await answer_callback_query(cq["id"], "⚠️ Video expired. Send it again.", show_alert=True)
                    return
                await answer_callback_query(cq["id"], "", show_alert=False)
                await ai_gif.start_gif_studio(
                    chat_id,
                    msg_id,
                    user_id,
                    {"video": {"file_id": media_item["fileId"], "file_size": 0}},
                )
                return

            if (data.startswith("act_ocr:") or data.startswith("act_stt:")) and chat_id and user_id:
                payload_id = data.split(":", 1)[1]
                act = "ocr" if data.startswith("act_ocr:") else "stt"
                await answer_callback_query(cq["id"], "⏳ Processing...", show_alert=False)
                await ai_chat.handle_quick_ai_action(chat_id, msg_id, user_id, payload_id, act)
                return

            if (data.startswith("img_stk:") or data.startswith("st_png:")) and chat_id:
                if await tools.handle_st_png_callback(cq, chat_id, msg_id, data):
                    return

            if data.startswith("img_") and chat_id and user_id:
                if await image_studio.handle_callback(cq, chat_id, msg_id, user_id, data):
                    return

            if data.startswith("av_") and chat_id and user_id:
                if await audio_studio.handle_callback(cq, chat_id, msg_id, user_id, data):
                    return

            if (data in ("cancel_pdf", "make_pdf") or data.startswith("pdf_pro_")) and chat_id and user_id:
                if await pdf_maker.handle_callback(cq, chat_id, msg_id, user_id, data):
                    return

            if data.startswith("yt_") and chat_id:
                if await downloader.handle_yt_callback(cq, chat_id, msg_id, user, data):
                    return

            if data == "check_subscription" and chat_id and user_id:
                is_member = await guard.verify_membership(user_id)
                if is_member:
                    await answer_callback_query(cq["id"], "✅ Verified successfully!", show_alert=False)
                    orig_reply_id = cq_msg.get("reply_to_message", {}).get("message_id")
                    await delete_message(chat_id, msg_id)
                    w_text, w_kb = config.get_hub_page(0, user.get("first_name", "User"))
                    await send_message(
                        chat_id,
                        w_text,
                        parse_mode="HTML",
                        reply_markup=w_kb,
                        reply_to_message_id=orig_reply_id,
                    )
                else:
                    await answer_callback_query(cq["id"], "❌ You have not joined the channel yet!", show_alert=True)
            return

        msg = update.get("message")
        if not msg:
            return

        chat_id = msg["chat"]["id"]
        chat_type = msg["chat"].get("type", "private")
        msg_id = msg["message_id"]
        sender = msg.get("from", {})
        user_id = sender.get("id")
        if user_id:
            asyncio.create_task(database.save_registered_user(sender))
        if msg.get("reply_to_message") and msg["reply_to_message"].get("from"):
            asyncio.create_task(database.save_user(msg["reply_to_message"]["from"]))

        config.bot_stats["requests"] += 1

        if user_id:
            allowed, wait_sec = guard.check_rate_limit(user_id)
            if not allowed:
                if guard.should_send_cooldown_notice(user_id):
                    await send_message(
                        chat_id,
                        f"<blockquote>⏳ <b>Too many requests.</b> Please wait <code>{wait_sec}s</code> before sending more.</blockquote>",
                        parse_mode="HTML",
                        reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
                        reply_to_message_id=msg_id,
                    )
                return

        text = msg.get("text") or msg.get("caption") or ""
        entities = (msg.get("entities") or []) + (msg.get("caption_entities") or [])
        cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""

        if cmd == "/start":
            await mode_manager.clear_all_modes(chat_id, user_id)
            parts = text.split()
            if len(parts) > 1 and (parts[1].startswith("srmeta_") or parts[1].startswith("synva_")):
                await vault_mgr.open_tg_link(chat_id, msg_id, user_id, parts[1], host_url)
                return

            if not await guard.require_verification(chat_id, user_id, reply_to_message_id=msg_id):
                return

            if len(parts) > 1 and parts[1] == "user":
                await inspector.handle_user_command(chat_id, msg_id, chat_type)
                return

            w_text, w_kb = config.get_hub_page(0, sender.get("first_name", "User"))
            await send_message(
                chat_id,
                w_text,
                parse_mode="HTML",
                reply_markup=w_kb,
                reply_to_message_id=msg_id,
            )
            return

        if not await guard.require_verification(chat_id, user_id, reply_to_message_id=msg_id):
            return

        if cmd in ("/girlfriend", "/boyfriend", "/assistant"):
            await ai_chat.handle_mode_command(chat_id, msg, user_id, cmd)
            return

        if cmd == "/rename":
            parts = text.split(None, 1)
            arg = parts[1].strip() if len(parts) > 1 else ""
            if await ai_chat.handle_rename_command(chat_id, msg, user_id, arg):
                return

        if cmd == "/checkin":
            parts = text.split(None, 1)
            arg = parts[1].strip() if len(parts) > 1 else ""
            if await ai_chat.handle_checkin_command(chat_id, msg, user_id, arg):
                return

        if cmd == "/cancel" and (int(chat_id), int(user_id)) in ai_chat.ai_sessions:
            if await ai_chat.handle_message(chat_id, msg, user_id, text):
                return

        if cmd:
            await mode_manager.clear_all_modes(chat_id, user_id)

        if not cmd:
            if text and await vault_mgr.handle_text_input(chat_id, msg_id, user_id, text, host_url):
                return
            if await pdf_maker.handle_photo(chat_id, msg, user_id):
                return
            if await pdf_maker.handle_pro_message(chat_id, msg, user_id, text):
                return
            if await image_studio.handle_message(chat_id, msg, user_id, text):
                return
            if await audio_studio.handle_message(chat_id, msg, user_id, text):
                return
            if await ai_voice.handle_message(chat_id, msg, user_id, text):
                return
            if await ai_tr.handle_message(chat_id, msg, user_id, text):
                return
            if await ai_gif.handle_message(chat_id, msg, user_id, text):
                return
            if await ai_chat.handle_message(chat_id, msg, user_id, text):
                return
            if await mode_manager.guard_active_mode(chat_id, msg_id, user_id):
                return

        if cmd == "/ai":
            await ai_chat.start_ai_chat(chat_id, msg_id, user_id)
            return

        if cmd == "/tts":
            await ai_voice.start_tts_studio(chat_id, msg_id, user_id)
            return

        if cmd == "/tr":
            await ai_tr.start_tr_studio(chat_id, msg_id, user_id, text, msg.get("reply_to_message"))
            return

        if cmd == "/gif":
            await ai_gif.start_gif_studio(chat_id, msg_id, user_id, msg)
            return

        if cmd == "/pdf":
            await pdf_maker.start_pdf_mode(chat_id, msg_id, user_id, msg)
            return

        if cmd == "/tpdf":
            parts = text.split(None, 1)
            prefill = parts[1].strip() if len(parts) > 1 else (
                (msg.get("reply_to_message", {}).get("text") or msg.get("reply_to_message", {}).get("caption") or "").strip()
            )
            await pdf_maker.start_text_to_pdf(chat_id, msg_id, user_id, prefill_text=prefill)
            return

        if cmd == "/img":
            await image_studio.start_image_studio(chat_id, msg_id, user_id)
            return

        if cmd == "/tpic":
            parts = text.split(None, 1)
            prefill = parts[1].strip() if len(parts) > 1 else (
                (msg.get("reply_to_message", {}).get("text") or msg.get("reply_to_message", {}).get("caption") or "").strip()
            )
            await image_studio.start_text_to_pic(chat_id, msg_id, user_id, prefill_text=prefill)
            return

        if cmd == "/av":
            await audio_studio.start_audio_studio(chat_id, msg_id, user_id)
            return

        if cmd == "/tools":
            await tools.send_tools_hub(chat_id, msg_id)
            return

        if cmd == "/help":
            await send_message(
                chat_id,
                config.STRINGS["help"],
                parse_mode="HTML",
                reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
                reply_to_message_id=msg_id,
            )
            return

        if cmd == "/testapi":
            await admin_panel.handle_testapi_command(chat_id, msg_id, user_id)
            return

        if cmd == "/admin":
            await admin_panel.handle_admin_command(chat_id, msg_id, user_id)
            return

        if cmd == "/broadcast":
            await admin_panel.handle_broadcast_command(chat_id, msg_id, user_id, msg, text)
            return

        if cmd == "/user":
            await inspector.handle_user_command(chat_id, msg_id, chat_type)
            return

        if cmd == "/chat":
            await inspector.handle_chat_command(chat_id, msg_id, chat_type)
            return

        if cmd == "/my":
            await inspector.handle_my_command(chat_id, msg_id, sender)
            return

        if cmd == "/info":
            await inspector.handle_info_command(chat_id, msg_id, msg)
            return

        if cmd == "/json":
            await inspector.handle_json_command(chat_id, msg_id, msg)
            return

        if cmd == "/id":
            await inspector.handle_id_command(chat_id, msg_id, msg, text)
            return

        if cmd == "/yt":
            parts = text.split(None, 1)
            query = parts[1].strip() if len(parts) > 1 else ""
            await downloader.handle_yt_command(chat_id, msg_id, query)
            return

        if cmd == "/dl":
            parts = text.split(None, 1)
            dl_url = parts[1].strip() if len(parts) > 1 else ""
            if not dl_url or "http" not in dl_url.lower():
                await send_message(
                    chat_id,
                    "<blockquote>📥 <b>Social Video Downloader</b></blockquote>\n<blockquote>Send <code>/dl &lt;video_url&gt;</code> or paste any TikTok, Instagram, Facebook, X, or YouTube link directly!</blockquote>",
                    parse_mode="HTML",
                    reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
                    reply_to_message_id=msg_id,
                )
                return
            await downloader.handle_video_download(chat_id, msg, dl_url)
            return

        if cmd == "/tiktok":
            await send_message(
                chat_id,
                "<blockquote>🎵 Send me a TikTok video or slideshow link 🔗</blockquote>",
                parse_mode="HTML",
                reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
                reply_to_message_id=msg_id,
            )
            return

        if cmd == "/qr":
            await tools.handle_qr_command(chat_id, msg, text)
            return

        if cmd == "/sticker":
            await tools.handle_sticker_command(chat_id, msg)
            return

        if cmd == "/font":
            await tools.handle_font_command(chat_id, msg_id, text)
            return

        if cmd == "/sup":
            await admin_panel.handle_sup_command(chat_id, msg_id)
            return

        if cmd == "/srmeta":
            parts = text.split()
            payload = parts[1] if len(parts) > 1 else ""
            if payload:
                await vault_mgr.open_tg_link(chat_id, msg_id, user_id, payload, host_url, from_chat_paste=True)
                return
            await send_message(
                chat_id,
                (
                    f"<blockquote>🔗 <b>Supported Links</b></blockquote>\n"
                    f"<blockquote>├─ 🤖 Supported bot links:\n"
                    f"├─ 🔗 Direct Media Links\n"
                    f"└─ 🔗 Shared Media Links</blockquote>\n"
                    f"<blockquote>⚠️ Please send a valid Direct or Share Link.</blockquote>"
                ),
                parse_mode="HTML",
                reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
                reply_to_message_id=msg_id,
            )
            return

        if cmd == "/stat":
            await admin_panel.handle_stat_command(chat_id, msg_id)
            return

        if msg.get("users_shared") or msg.get("user_shared"):
            await inspector.handle_shared_users(chat_id, msg_id, msg)
            return

        if msg.get("chat_shared"):
            await inspector.handle_shared_chat(chat_id, msg_id, msg)
            return

        if f"{host_url}/sr/" in text or "/sr/sr-" in text:
            match_sr = re.search(r"/sr/([^\s?#]+)", text)
            filename = match_sr.group(1) if match_sr else ""
            await vault_mgr.open_tg_link(chat_id, msg_id, user_id, filename, host_url, from_chat_paste=True)
            return

        if downloader.is_supported_social_url(text):
            await downloader.handle_video_download(chat_id, msg, text)
            return

        if tools.is_shortener_url(text):
            if await tools.handle_unshorten(chat_id, msg_id, text):
                return

        match_param = re.search(r"(?:[?&]start=|^)((?:srmeta|synva)_[a-zA-Z0-9]+)(?:\s|$)", text.strip())
        if match_param:
            await vault_mgr.open_tg_link(chat_id, msg_id, user_id, match_param.group(1), host_url, from_chat_paste=True)
            return

        if await inspector.handle_media_and_entities_inspection(chat_id, msg_id, msg, sender, text, entities, host_url):
            return

        if text and not text.startswith("/"):
            await send_message(
                chat_id,
                config.STRINGS["guide"],
                parse_mode="HTML",
                reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
                reply_to_message_id=msg_id,
            )
    except Exception as exc:
        logger.error("process_update error: %s", redact_secret(str(exc)))
