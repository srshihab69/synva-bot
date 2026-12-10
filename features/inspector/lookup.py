import asyncio
import html
import json
import re
import secrets

from core import config, database, user_client
from core.telegram_api import (
    copy_button,
    reply_params,
    send_chat_action,
    send_file_bytes,
    send_message,
    tg_api,
)
from features.media.tools import stylize_text
from features.vault import manager as vault_mgr


def estimate_reg_date(uid) -> str:
    try:
        uid = int(uid)
    except Exception:
        return "N/A"
    if uid <= 0:
        return "N/A"

    milestones = [
        (1000000, 2013.7),
        (50000000, 2014.6),
        (100000000, 2015.4),
        (200000000, 2016.2),
        (350000000, 2017.3),
        (550000000, 2018.4),
        (800000000, 2019.4),
        (1150000000, 2020.4),
        (1700000000, 2021.4),
        (5000000000, 2022.1),
        (5800000000, 2023.1),
        (6700000000, 2024.1),
        (7600000000, 2025.1),
        (8400000000, 2026.1),
        (9200000000, 2026.95),
    ]
    months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

    if uid <= milestones[0][0]:
        val = milestones[0][1]
    elif uid >= milestones[-1][0]:
        val = milestones[-1][1]
    else:
        val = milestones[-1][1]
        for i in range(len(milestones) - 1):
            id1, t1 = milestones[i]
            id2, t2 = milestones[i + 1]
            if id1 <= uid <= id2:
                ratio = (uid - id1) / max(id2 - id1, 1)
                val = t1 + ratio * (t2 - t1)
                break

    year = int(val)
    month_idx = min(11, max(0, int((val - year) * 12)))
    return f"~{months[month_idx]} {year}"


async def resolve_registration_month(
    user_id=None,
    username: str | None = None,
    is_bot: bool | None = None,
) -> str | None:
    if is_bot:
        return None

    uid_int = None
    if user_id is not None:
        try:
            parsed = int(user_id)
            if parsed > 0:
                uid_int = parsed
        except Exception:
            uid_int = None

    clean_uname = username.lstrip("@").strip() if isinstance(username, str) and username.strip() else None

    cached_reg = await database.get_registration_month(user_id=uid_int, username=clean_uname)
    if database.is_valid_registration_month(cached_reg):
        return cached_reg

    if not user_client.is_user_client_ready():
        return None

    target = clean_uname or uid_int
    if not target:
        return None

    reg_month = await user_client.get_registration_month(target, is_bot=is_bot, timeout=8.0)
    if database.is_valid_registration_month(reg_month):
        await database.save_registration_month(
            user_id=uid_int,
            registration_month=reg_month,
            username=clean_uname,
        )
        return reg_month.strip()

    return None


def extract_utf16_entity(text: str, offset: int, length: int) -> str:
    encoded = text.encode("utf-16-le")
    return encoded[offset * 2 : (offset + length) * 2].decode("utf-16-le", errors="ignore")


def extract_forward_block(msg: dict) -> str:
    if not any(k in msg for k in ("forward_origin", "forward_from", "forward_from_chat", "forward_sender_name")):
        return ""

    f_id = "N/A"
    f_name = "Protected Source"
    f_type = "Forwarded"
    f_extra = ""

    origin = msg.get("forward_origin")
    if origin:
        otype = origin.get("type")
        if otype == "user":
            u = origin.get("sender_user", {})
            asyncio.create_task(database.save_user(u))
            f_id = u.get("id", "N/A")
            f_name = u.get("first_name", "User")
            f_type = "User"
            if u.get("username"):
                f_extra = f"\n├─ 🏷️ Handle: @{html.escape(u['username'])}"
        elif otype == "hidden_user":
            f_id = "Hidden"
            f_name = origin.get("sender_user_name", "Hidden User")
            f_type = "Hidden User"
        elif otype == "chat":
            c = origin.get("sender_chat", {})
            asyncio.create_task(database.save_user(c))
            f_id = c.get("id", "N/A")
            f_name = c.get("title", "Group")
            f_type = "Group"
            if c.get("username"):
                f_extra = f"\n├─ 🏷️ Handle: @{html.escape(c['username'])}"
        elif otype == "channel":
            c = origin.get("chat", {})
            asyncio.create_task(database.save_user(c))
            f_id = c.get("id", "N/A")
            f_name = c.get("title", "Channel")
            f_type = "Channel"
            if c.get("username"):
                f_extra = f"\n├─ 🏷️ Handle: @{html.escape(c['username'])}"
            if origin.get("message_id"):
                f_extra += f"\n├─ 🧾 Post ID: <code>{origin['message_id']}</code>"
    elif msg.get("forward_from"):
        u = msg["forward_from"]
        asyncio.create_task(database.save_user(u))
        f_id = u.get("id", "N/A")
        f_name = u.get("first_name", "User")
        f_type = "User"
        if u.get("username"):
            f_extra = f"\n├─ 🏷️ Handle: @{html.escape(u['username'])}"
    elif msg.get("forward_from_chat"):
        c = msg["forward_from_chat"]
        asyncio.create_task(database.save_user(c))
        f_id = c.get("id", "N/A")
        f_name = c.get("title", "Channel/Group")
        f_type = c.get("type", "Chat").title()
        if c.get("username"):
            f_extra = f"\n├─ 🏷️ Handle: @{html.escape(c['username'])}"
    elif msg.get("forward_sender_name"):
        f_id = "Hidden"
        f_name = msg["forward_sender_name"]
        f_type = "Hidden User"

    return (
        f"<blockquote>📩 <b>Forwarded Origin</b></blockquote>\n"
        f"<blockquote>┌─ 🆔 Source ID: <code>{html.escape(str(f_id))}</code>\n"
        f"├─ 👤 Name: <code>{html.escape(str(f_name))}</code>{f_extra}\n"
        f"└─ 📌 Type: <code>{html.escape(f_type)}</code></blockquote>\n"
    )


async def resolve_premium_status(user_id: int, chat_id: int, chat_info: dict):
    cached = await database.lookup_user_by_id(user_id)
    if cached and cached.get("is_premium") is not None:
        return cached["is_premium"]

    for target_chat in dict.fromkeys((config.VERIFY_CHANNEL, chat_id)):
        mem_res = await tg_api("getChatMember", {"chat_id": target_chat, "user_id": user_id})
        if mem_res and mem_res.get("ok"):
            mem_user = mem_res.get("result", {}).get("user")
            if mem_user:
                asyncio.create_task(database.save_user(mem_user))
                if "is_premium" in mem_user:
                    return bool(mem_user["is_premium"])
                return False

    if chat_info and chat_info.get("emoji_status_custom_emoji_id"):
        return True
    return None


def format_profile_card(title: str, profile: dict) -> tuple:
    uid = profile.get("id") or profile.get("user_id") or "N/A"
    first_name = profile.get("first_name") or profile.get("title") or ""
    last_name = profile.get("last_name") or ""
    full_name = f"{first_name} {last_name}".strip() or "Hidden Name"
    username = profile.get("username") or ""
    lang = profile.get("language_code") or "N/A"
    bio = profile.get("bio") or profile.get("description") or ""
    ctype = (profile.get("type") or "private").title()
    prem = profile.get("is_premium")
    prem_str = "✅" if prem is True else ("❌" if prem is False else "🔒 Private")
    raw_reg = profile.get("registration_month")
    reg_display = raw_reg.strip() if database.is_valid_registration_month(raw_reg) else "Unavailable"

    name_html = (
        f'<a href="https://t.me/{html.escape(username, quote=True)}">{html.escape(full_name)}</a>'
        if username
        else f"<code>{html.escape(full_name)}</code>"
    )
    uname_display = f"@{html.escape(username)}" if username else "None"
    bio_line = f"\n├─ 📝 Bio: <i>{html.escape(bio[:120])}</i>" if bio else ""

    if ctype.lower() in ("channel", "group", "supergroup"):
        card = (
            f"<blockquote>🔍 <b>{html.escape(title)}</b></blockquote>\n"
            f"<blockquote>┌─ 🆔 ID: <code>{uid}</code>\n"
            f"├─ 📛 Title: {name_html}\n"
            f"├─ 🏷️ Handle: {uname_display}\n"
            f"├─ 📌 Type: <code>{html.escape(ctype)}</code>{bio_line}\n"
            f"└─ 🔗 Link: {'https://t.me/' + html.escape(username) if username else 'Private'}</blockquote>"
        )
    else:
        card = (
            f"<blockquote>🔍 <b>{html.escape(title)}</b></blockquote>\n"
            f"<blockquote>┌─ 🆔 ID: <code>{uid}</code>\n"
            f"├─ 👤 Name: {name_html}\n"
            f"├─ 🏷️ User: {uname_display}\n"
            f"├─ 🌐 Lang: <code>{html.escape(str(lang))}</code>\n"
            f"├─ ⭐ Prem: {prem_str}{bio_line}\n"
            f"└─ 📅 Registration: <code>{html.escape(reg_display)}</code></blockquote>"
        )

    buttons = []
    c_btn = copy_button("Copy ID", str(uid))
    if c_btn:
        buttons.append([c_btn])
    if username:
        btn_text = "💬 Open Profile" if ctype.lower() == "private" else "🔗 Open Chat"
        buttons.append([{"text": btn_text, "url": f"https://t.me/{username}", "style": "primary"}])
    buttons.append([config.CLOSE_BUTTON])
    return card, buttons


async def handle_inline_query(iq: dict):
    iq_id = iq["id"]
    query = (iq.get("query") or "").strip()
    results = []

    match_payload = re.search(r"((?:srmeta|synva)_[a-zA-Z0-9]+)", query)
    if match_payload:
        payload = match_payload.group(1)
        media_item = await database.get_media(payload)
        if media_item and media_item.get("fileId") and not await vault_mgr.is_media_restricted(payload, media_item):
            ftype = media_item.get("fileType")
            fid = media_item.get("fileId")
            type_map = {
                "photo": ("photo", "photo_file_id"),
                "video": ("video", "video_file_id"),
                "gif": ("gif", "gif_file_id"),
                "document": ("document", "document_file_id"),
                "audio": ("audio", "audio_file_id"),
                "voice": ("voice", "voice_file_id"),
                "sticker": ("sticker", "sticker_file_id"),
            }
            if ftype in type_map:
                res_type, field = type_map[ftype]
                item = {"type": res_type, "id": f"media_{payload}", field: fid}
                if res_type != "sticker":
                    item["title"] = f"Shared {ftype.title()}"
                    item["caption"] = f"✨ Shared via <b>{config.BOT_NAME}</b>"
                    item["parse_mode"] = "HTML"
                results.append(item)

    if query and not results:
        for idx, (style_name, styled) in enumerate(stylize_text(query[:100])[:6]):
            results.append(
                {
                    "type": "article",
                    "id": f"font_{idx}",
                    "title": f"{style_name}: {styled[:40]}",
                    "description": "Tap to send this styled text",
                    "input_message_content": {"message_text": styled},
                }
            )
    elif not query:
        results.append(
            {
                "type": "article",
                "id": "help_inline",
                "title": f"{config.BOT_NAME} • Inline Tools",
                "description": "Type any text for stylish fonts or paste a share link",
                "input_message_content": {
                    "message_text": f"🤖 Try <b>{config.BOT_NAME}</b> for Media Links, Video Downloads &amp; User Info!",
                    "parse_mode": "HTML",
                },
            }
        )

    await tg_api("answerInlineQuery", {"inline_query_id": iq_id, "results": results, "cache_time": 10})


async def handle_user_command(chat_id: int, msg_id: int, chat_type: str):
    if chat_type != "private":
        bot_u = config.bot_state["username"]
        markup = (
            {"inline_keyboard": [[{"text": "👤 Open Private Chat", "url": f"https://t.me/{bot_u}?start=user", "style": "primary"}], [config.CLOSE_BUTTON]]}
            if bot_u
            else {"inline_keyboard": [[config.CLOSE_BUTTON]]}
        )
        await send_message(
            chat_id,
            "<blockquote>👤 <b>User Selector</b></blockquote>\n<blockquote>Tap the button below to open this feature in private chat.</blockquote>",
            parse_mode="HTML",
            reply_markup=markup,
            reply_to_message_id=msg_id,
        )
        return

    res_u = await send_message(
        chat_id,
        (
            f"<blockquote>👤 <b>User &amp; Bot Selector</b></blockquote>\n"
            f"<blockquote>Tap a button below to choose any user or bot and view full profile details. 🚀</blockquote>"
        ),
        parse_mode="HTML",
        reply_markup=config.USER_INFO_KEYBOARD,
        reply_to_message_id=msg_id,
    )
    if res_u and not res_u.get("ok"):
        fallback_kb = {
            "keyboard": [
                [
                    {
                        "text": "👤 Select User",
                        "request_users": {
                            "request_id": 101,
                            "user_is_bot": False,
                            "request_name": True,
                            "request_username": True,
                            "request_photo": True,
                        },
                    }
                ]
            ],
            "resize_keyboard": True,
            "one_time_keyboard": True,
        }
        await send_message(
            chat_id,
            "<blockquote>👤 <b>User Selector</b></blockquote>\n<blockquote>Tap the button below to select a user.</blockquote>",
            parse_mode="HTML",
            reply_markup=fallback_kb,
            reply_to_message_id=msg_id,
        )


async def handle_chat_command(chat_id: int, msg_id: int, chat_type: str):
    if chat_type != "private":
        await send_message(
            chat_id,
            f"<blockquote>💬 Please use <b>/chat</b> in private chat with {config.BOT_NAME}.</blockquote>",
            parse_mode="HTML",
            reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
            reply_to_message_id=msg_id,
        )
        return

    res_c = await send_message(
        chat_id,
        (
            f"<blockquote>💬 <b>Group &amp; Channel Selector</b></blockquote>\n"
            f"<blockquote>Select any group or channel using the buttons below to view its ID &amp; details. 🚀</blockquote>"
        ),
        parse_mode="HTML",
        reply_markup=config.CHAT_INFO_KEYBOARD,
        reply_to_message_id=msg_id,
    )
    if res_c and not res_c.get("ok"):
        fallback_ckb = {
            "keyboard": [
                [
                    {
                        "text": "👥 Select Group",
                        "request_chat": {
                            "request_id": 201,
                            "chat_is_channel": False,
                            "request_title": True,
                            "request_username": True,
                            "request_photo": True,
                        },
                    },
                    {
                        "text": "📢 Select Channel",
                        "request_chat": {
                            "request_id": 202,
                            "chat_is_channel": True,
                            "request_title": True,
                            "request_username": True,
                            "request_photo": True,
                        },
                    },
                ]
            ],
            "resize_keyboard": True,
            "one_time_keyboard": True,
        }
        await send_message(
            chat_id,
            "<blockquote>💬 <b>Group &amp; Channel Selector</b></blockquote>\n<blockquote>Tap a button below to select a chat.</blockquote>",
            parse_mode="HTML",
            reply_markup=fallback_ckb,
            reply_to_message_id=msg_id,
        )


async def handle_my_command(chat_id: int, msg_id: int, sender: dict):
    full_name = f"{sender.get('first_name', '')} {sender.get('last_name', '')}".strip()
    uname = f"@{html.escape(sender['username'])}" if sender.get("username") else "N/A"
    lang = html.escape(sender.get("language_code") or "N/A")
    buttons = []
    c_btn = copy_button("Copy My ID", str(sender.get("id", "")))
    if c_btn:
        buttons.append([c_btn])
    buttons.append([config.CLOSE_BUTTON])
    await send_message(
        chat_id,
        (
            f"<blockquote>🆔 <b>Your Profile Card</b></blockquote>\n"
            f"<blockquote>┌─ 🆔 ID: <code>{sender.get('id')}</code>\n"
            f"├─ 👤 Name: <code>{html.escape(full_name)}</code>\n"
            f"├─ 🏷️ User: {uname}\n"
            f"├─ 🌐 Lang: <code>{lang}</code>\n"
            f"└─ ⭐ Prem: {'✅' if sender.get('is_premium') else '❌'}</blockquote>"
        ),
        parse_mode="HTML",
        reply_markup={"inline_keyboard": buttons},
        reply_to_message_id=msg_id,
    )


async def handle_info_command(chat_id: int, msg_id: int, msg: dict):
    target_msg = msg.get("reply_to_message") or msg
    t_from = target_msg.get("from", {})
    t_id = t_from.get("id", "N/A")
    t_name = f"{t_from.get('first_name', '')} {t_from.get('last_name', '')}".strip() or "Unknown"
    t_user = f"@{html.escape(t_from['username'])}" if t_from.get("username") else "N/A"
    t_lang = html.escape(t_from.get("language_code") or "N/A")
    fwd_block = extract_forward_block(target_msg)
    info_text = (
        f"<blockquote>🔎 <b>Message Inspector</b></blockquote>\n"
        f"<blockquote>┌─ 🆔 Msg ID: <code>{target_msg.get('message_id')}</code>\n"
        f"├─ 👤 Sender ID: <code>{t_id}</code>\n"
        f"├─ 📛 Name: <code>{html.escape(t_name)}</code>\n"
        f"├─ 🏷️ User: {t_user}\n"
        f"├─ 🌐 Lang: <code>{t_lang}</code>\n"
        f"├─ 🤖 Bot: {'✅' if t_from.get('is_bot') else '❌'}\n"
        f"└─ ⭐ Prem: {'✅' if t_from.get('is_premium') else '❌'}</blockquote>"
    )
    if fwd_block:
        info_text = fwd_block + info_text
    buttons = []
    c_btn = copy_button("Copy Sender ID", str(t_id))
    if c_btn:
        buttons.append([c_btn])
    buttons.append([config.CLOSE_BUTTON])
    await send_message(
        chat_id,
        info_text,
        parse_mode="HTML",
        reply_markup={"inline_keyboard": buttons},
        reply_to_message_id=msg_id,
    )


async def handle_json_command(chat_id: int, msg_id: int, msg: dict):
    target_obj = msg.get("reply_to_message") or msg
    pretty = json.dumps(target_obj, indent=2, ensure_ascii=False)
    if len(pretty) <= 3800:
        await send_message(
            chat_id,
            f"<blockquote>🧩 <b>Raw Message JSON</b></blockquote>\n<pre><code class=\"language-json\">{html.escape(pretty)}</code></pre>",
            parse_mode="HTML",
            reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
            reply_to_message_id=msg_id,
        )
    else:
        await send_chat_action(chat_id, "upload_document")
        await send_file_bytes(
            "sendDocument",
            "document",
            chat_id,
            pretty.encode("utf-8"),
            f"msg_{target_obj.get('message_id', 'raw')}.json",
            "application/json",
            caption="<blockquote>🧩 <b>Raw Message JSON</b></blockquote>",
            reply_to_message_id=msg_id,
            reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
        )


async def handle_id_command(chat_id: int, msg_id: int, msg: dict, text: str):
    args = text.split()
    if msg.get("reply_to_message"):
        r_msg = msg["reply_to_message"]
        r_user = r_msg.get("from", {})
        ruid = r_user.get("id", "N/A")
        rname = html.escape(r_user.get("first_name", "User"))
        reg_month = None
        if not r_user.get("is_bot"):
            reg_month = await resolve_registration_month(
                user_id=ruid,
                username=r_user.get("username"),
                is_bot=bool(r_user.get("is_bot")),
            )
        reg_display = reg_month if database.is_valid_registration_month(reg_month) else "Unavailable"
        buttons = []
        c_btn = copy_button("Copy ID", str(ruid))
        if c_btn:
            buttons.append([c_btn])
        buttons.append([config.CLOSE_BUTTON])
        await send_message(
            chat_id,
            (
                f"<blockquote>🆔 <b>Sender ID</b></blockquote>\n"
                f"<blockquote>┌─ 🆔 User ID: <code>{ruid}</code>\n"
                f"├─ 👤 Name: <code>{rname}</code>\n"
                f"└─ 📅 Registration: <code>{html.escape(reg_display)}</code></blockquote>"
            ),
            parse_mode="HTML",
            reply_markup={"inline_keyboard": buttons},
            reply_to_message_id=msg_id,
        )
    elif len(args) > 1:
        await send_chat_action(chat_id, "typing")
        target = args[1] if args[1].startswith("@") else f"@{args[1]}"
        res = await tg_api("getChat", {"chat_id": target})
        cached = await database.lookup_user_by_username(target)

        merged_profile = dict(cached or {})
        if res and res.get("ok"):
            chat_res = res["result"]
            merged_profile.update({k: v for k, v in chat_res.items() if v is not None})
            await database.save_user(merged_profile)

        if merged_profile and (merged_profile.get("id") or merged_profile.get("user_id")):
            ctype = (merged_profile.get("type") or "private").lower()
            is_bot = merged_profile.get("is_bot")
            if ctype == "private" and not is_bot:
                reg_month = await resolve_registration_month(
                    user_id=merged_profile.get("id") or merged_profile.get("user_id"),
                    username=merged_profile.get("username") or target,
                    is_bot=is_bot,
                )
                if reg_month:
                    merged_profile["registration_month"] = reg_month

            card, buttons = format_profile_card("Lookup Result", merged_profile)
            photo_id = merged_profile.get("photo_id")
            if photo_id:
                await send_chat_action(chat_id, "upload_photo")
                p_res = await tg_api(
                    "sendPhoto",
                    {
                        "chat_id": chat_id,
                        "photo": photo_id,
                        "caption": card,
                        "parse_mode": "HTML",
                        "reply_parameters": reply_params(msg_id),
                        "reply_markup": {"inline_keyboard": buttons},
                    },
                )
                if p_res and p_res.get("ok"):
                    return
            await send_message(
                chat_id,
                card,
                parse_mode="HTML",
                reply_markup={"inline_keyboard": buttons},
                reply_to_message_id=msg_id,
            )
        else:
            await send_message(
                chat_id,
                (
                    f"<blockquote>❌ <b>Not Found: {html.escape(target)}</b></blockquote>\n"
                    f"<blockquote>Could not find this handle right now.\n"
                    f"💡 Use <b>/user</b> or <b>/chat</b> to inspect any private user or group.</blockquote>"
                ),
                parse_mode="HTML",
                reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
                reply_to_message_id=msg_id,
            )
    else:
        await send_message(
            chat_id,
            config.STRINGS["id_err"],
            parse_mode="HTML",
            reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
            reply_to_message_id=msg_id,
        )


async def handle_shared_users(chat_id: int, msg_id: int, msg: dict):
    shared_obj = None
    if msg.get("users_shared") and msg["users_shared"].get("users"):
        shared_obj = msg["users_shared"]["users"][0]
    elif msg.get("user_shared"):
        shared_obj = {"user_id": msg["user_shared"].get("user_id")}

    status_res = await send_message(
        chat_id,
        "<blockquote>🔎 <b>Loading user profile...</b></blockquote>",
        parse_mode="HTML",
        reply_markup=config.HIDE_KEYBOARD,
        reply_to_message_id=msg_id,
    )
    status_msg_id = status_res["result"]["message_id"] if (status_res and status_res.get("ok")) else None

    if shared_obj and shared_obj.get("user_id"):
        shared_user_id = shared_obj["user_id"]
        await send_chat_action(chat_id, "typing")
        existing = await database.lookup_user_by_id(shared_user_id) or {}
        res = await tg_api("getChat", {"chat_id": shared_user_id})
        chat_info = res["result"] if (res and res.get("ok")) else {}

        first_name = chat_info.get("first_name") or shared_obj.get("first_name") or existing.get("first_name") or ""
        last_name = chat_info.get("last_name") or shared_obj.get("last_name") or existing.get("last_name") or ""
        username = chat_info.get("username") or shared_obj.get("username") or existing.get("username") or ""
        bio = chat_info.get("bio") or existing.get("bio") or ""
        lang = existing.get("language_code") or "N/A"
        photo_list = shared_obj.get("photo") or []
        photo_id = photo_list[-1].get("file_id") if photo_list else existing.get("photo_id")

        prem_val = await resolve_premium_status(shared_user_id, chat_id, chat_info)
        if prem_val is None and "is_premium" in existing:
            prem_val = existing["is_premium"]

        profile_data = {
            "id": shared_user_id,
            "first_name": first_name,
            "last_name": last_name,
            "username": username or None,
            "language_code": None if lang == "N/A" else lang,
            "is_premium": prem_val,
            "is_bot": existing.get("is_bot"),
            "bio": bio,
            "photo_id": photo_id,
            "type": "private",
        }

        card, buttons = format_profile_card("Shared User Info", profile_data)

        log_text = (
            f"<blockquote>👤 <b>User Profile Logged</b></blockquote>\n"
            f"<blockquote>┌─ 🆔 ID: <code>{shared_user_id}</code>\n"
            f"├─ 👤 Name: <code>{html.escape((first_name + ' ' + last_name).strip() or 'Hidden')}</code>\n"
            f"└─ 🏷️ User: {'@' + html.escape(username) if username else 'None'}</blockquote>"
        )
        await database.save_user(profile_data, log_to_group_text=log_text)

        if photo_id:
            await send_chat_action(chat_id, "upload_photo")
            p_res = await tg_api(
                "sendPhoto",
                {
                    "chat_id": chat_id,
                    "photo": photo_id,
                    "caption": card,
                    "parse_mode": "HTML",
                    "reply_parameters": reply_params(msg_id),
                    "reply_markup": {"inline_keyboard": buttons},
                },
            )
            if p_res and p_res.get("ok"):
                if status_msg_id:
                    await tg_api("deleteMessage", {"chat_id": chat_id, "message_id": status_msg_id})
                return

        if status_msg_id:
            await tg_api(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": status_msg_id,
                    "text": card,
                    "parse_mode": "HTML",
                    "reply_markup": {"inline_keyboard": buttons},
                },
            )
        else:
            await send_message(
                chat_id,
                card,
                parse_mode="HTML",
                reply_markup={"inline_keyboard": buttons},
                reply_to_message_id=msg_id,
            )


async def handle_shared_chat(chat_id: int, msg_id: int, msg: dict):
    cs = msg["chat_shared"]
    shared_chat_id = cs.get("chat_id")
    status_res = await send_message(
        chat_id,
        "<blockquote>🔎 <b>Loading chat details...</b></blockquote>",
        parse_mode="HTML",
        reply_markup=config.HIDE_KEYBOARD,
        reply_to_message_id=msg_id,
    )
    status_msg_id = status_res["result"]["message_id"] if (status_res and status_res.get("ok")) else None

    if shared_chat_id:
        await send_chat_action(chat_id, "typing")
        existing = await database.lookup_user_by_id(shared_chat_id) or {}
        res = await tg_api("getChat", {"chat_id": shared_chat_id})
        chat_info = res["result"] if (res and res.get("ok")) else {}
        title = chat_info.get("title") or cs.get("title") or existing.get("first_name") or "Hidden Chat"
        username = chat_info.get("username") or cs.get("username") or existing.get("username") or ""
        ctype = chat_info.get("type") or ("channel" if cs.get("request_id") == 202 else "group")
        desc = chat_info.get("description") or existing.get("bio") or ""
        photo_list = cs.get("photo") or []
        photo_id = photo_list[-1].get("file_id") if photo_list else existing.get("photo_id")

        profile_data = {
            "id": shared_chat_id,
            "first_name": title,
            "username": username or None,
            "type": ctype,
            "bio": desc,
            "photo_id": photo_id,
        }
        await database.save_user(profile_data)
        card, buttons = format_profile_card("Shared Chat Info", profile_data)

        if photo_id:
            await send_chat_action(chat_id, "upload_photo")
            p_res = await tg_api(
                "sendPhoto",
                {
                    "chat_id": chat_id,
                    "photo": photo_id,
                    "caption": card,
                    "parse_mode": "HTML",
                    "reply_parameters": reply_params(msg_id),
                    "reply_markup": {"inline_keyboard": buttons},
                },
            )
            if p_res and p_res.get("ok"):
                if status_msg_id:
                    await tg_api("deleteMessage", {"chat_id": chat_id, "message_id": status_msg_id})
                return

        if status_msg_id:
            await tg_api(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": status_msg_id,
                    "text": card,
                    "parse_mode": "HTML",
                    "reply_markup": {"inline_keyboard": buttons},
                },
            )
        else:
            await send_message(
                chat_id,
                card,
                parse_mode="HTML",
                reply_markup={"inline_keyboard": buttons},
                reply_to_message_id=msg_id,
            )


async def handle_media_and_entities_inspection(
    chat_id: int,
    msg_id: int,
    msg: dict,
    sender: dict,
    text: str,
    entities: list,
    host_url: str,
) -> bool:
    final_message = extract_forward_block(msg)
    inline_buttons = []

    media_keys = ("photo", "video", "animation", "sticker", "document", "audio", "voice")
    if any(k in msg for k in media_keys):
        await send_chat_action(chat_id, "typing")
        file_obj = None
        file_type_name = "file"
        m_type = ""
        m_extra = ""
        size_str = "N/A"
        is_pdf_doc = False
        is_image_doc = False

        if msg.get("photo"):
            file_obj = msg["photo"][-1]
            m_type = "📷 Photo Detected"
            file_type_name = "photo"
            size_str = f"{round((file_obj.get('file_size') or 0) / 1024, 2)} KB" if file_obj.get("file_size") else "N/A"
            if (file_obj.get("file_size") or 0) >= 1024 * 1024:
                size_str = f"{round(file_obj['file_size'] / (1024 * 1024), 2)} MB"
            m_extra = f"\n├─ 📐 Res: <code>{file_obj.get('width')}x{file_obj.get('height')}</code>\n├─ 📊 Size: <code>{size_str}</code>"
        elif msg.get("video"):
            file_obj = msg["video"]
            m_type = "🎬 Video Detected"
            file_type_name = "video"
            fsize = file_obj.get("file_size") or 0
            size_str = f"{round(fsize / (1024 * 1024), 2)} MB" if fsize >= 1024 * 1024 else (f"{round(fsize / 1024, 2)} KB" if fsize else "N/A")
            m_extra = (
                f"\n├─ 📐 Res: <code>{file_obj.get('width')}x{file_obj.get('height')}</code>"
                f"\n├─ ⏳ Duration: <code>{file_obj.get('duration', 0)}s</code>"
                f"\n├─ 📊 Size: <code>{size_str}</code>"
            )
        elif msg.get("animation"):
            file_obj = msg["animation"]
            m_type = "🎞️ GIF Detected"
            file_type_name = "gif"
            fsize = file_obj.get("file_size") or 0
            size_str = f"{round(fsize / (1024 * 1024), 2)} MB" if fsize >= 1024 * 1024 else (f"{round(fsize / 1024, 2)} KB" if fsize else "N/A")
            m_extra = f"\n├─ 📛 Name: <code>{html.escape(file_obj.get('file_name') or 'Animation')}</code>\n├─ 📊 Size: <code>{size_str}</code>"
        elif msg.get("sticker"):
            file_obj = msg["sticker"]
            m_type = "🎭 Sticker Detected"
            file_type_name = "sticker"
            fsize = file_obj.get("file_size") or 0
            size_str = f"{round(fsize / 1024, 2)} KB" if fsize else "N/A"
            m_extra = (
                f"\n├─ 📦 Set: <code>{html.escape(file_obj.get('set_name') or 'None')}</code>"
                f"\n├─ 😀 Emoji: <code>{html.escape(file_obj.get('emoji') or 'N/A')}</code>"
                f"\n├─ 📊 Size: <code>{size_str}</code>"
            )
        elif msg.get("document"):
            file_obj = msg["document"]
            m_type = "📄 File Detected"
            file_type_name = "document"
            fsize = file_obj.get("file_size") or 0
            size_str = f"{round(fsize / (1024 * 1024), 2)} MB" if fsize >= 1024 * 1024 else (f"{round(fsize / 1024, 2)} KB" if fsize else "N/A")
            raw_mime = str(file_obj.get("mime_type") or "").lower()
            mime = html.escape(raw_mime or "unknown")
            fname_low = str(file_obj.get("file_name") or "").lower()
            is_pdf_doc = raw_mime == "application/pdf" or fname_low.endswith(".pdf")
            is_image_doc = raw_mime.startswith("image/") or fname_low.endswith((".webp", ".png", ".jpg", ".jpeg"))
            m_extra = (
                f"\n├─ 📛 Name: <code>{html.escape(file_obj.get('file_name') or 'Document')}</code>"
                f"\n├─ 🧩 MIME: <code>{mime}</code>"
                f"\n├─ 📊 Size: <code>{size_str}</code>"
            )
        elif msg.get("audio"):
            file_obj = msg["audio"]
            m_type = "🎵 Audio Detected"
            file_type_name = "audio"
            fsize = file_obj.get("file_size") or 0
            size_str = f"{round(fsize / (1024 * 1024), 2)} MB" if fsize >= 1024 * 1024 else (f"{round(fsize / 1024, 2)} KB" if fsize else "N/A")
            m_extra = f"\n├─ ⏳ Duration: <code>{file_obj.get('duration', 0)}s</code>\n├─ 📊 Size: <code>{size_str}</code>"
        elif msg.get("voice"):
            file_obj = msg["voice"]
            m_type = "🎤 Voice Detected"
            file_type_name = "voice"
            fsize = file_obj.get("file_size") or 0
            size_str = f"{round(fsize / 1024, 2)} KB" if fsize else "N/A"
            m_extra = f"\n├─ ⏳ Duration: <code>{file_obj.get('duration', 0)}s</code>\n├─ 📊 Size: <code>{size_str}</code>"

        browser_direct_link = ""
        share_deep_link = ""
        m_id = ""
        m_uid = ""
        payload_id = ""

        if file_obj and file_obj.get("file_id"):
            m_id = file_obj["file_id"]
            m_uid = file_obj.get("file_unique_id", "N/A")
            rand_a = secrets.token_hex(4)
            rand_b = secrets.token_hex(4)
            browser_filename = f"sr-{file_type_name}-{rand_a}"
            payload_id = f"synva_{rand_b}"

            file_path = ""
            file_res = await tg_api("getFile", {"file_id": m_id})
            if file_res and file_res.get("ok"):
                file_path = file_res["result"].get("file_path") or ""

            media_object = {
                "type": "media",
                "filePath": file_path,
                "fileId": m_id,
                "fileType": file_type_name,
                "size": size_str,
                "user": sender,
                "vaultId": payload_id,
                "browserKey": browser_filename,
                "shareKey": payload_id,
            }
            await database.save_media(browser_filename, media_object)
            await database.save_media(payload_id, media_object)
            await vault_mgr.register_media_vault(payload_id, browser_filename, payload_id, sender.get("id") or 0, file_type_name)
            config.bot_stats["media_generated"] += 1

            browser_direct_link = f"{host_url}/sr/{browser_filename}"
            current_bot = config.bot_state["username"] or "SynvaBot"
            share_deep_link = f"https://t.me/{current_bot}?start={payload_id}"

        final_message += (
            f"<blockquote>✨ <b>{m_type}</b></blockquote>\n"
            f"<blockquote>┌─ 🆔 File ID: <code>{html.escape(m_id)}</code>\n"
            f"├─ 🔑 Unique ID: <code>{html.escape(m_uid)}</code>{m_extra}\n"
            f"└─ 🔗 Direct Link: <code>{html.escape(browser_direct_link)}</code></blockquote>\n"
        )
        copy_row = []
        c_fid = copy_button("Copy File ID", m_id)
        if c_fid:
            copy_row.append(c_fid)
        c_lnk = copy_button("Copy Link", browser_direct_link)
        if c_lnk:
            copy_row.append(c_lnk)
        if copy_row:
            inline_buttons.append(copy_row)

        if payload_id:
            if file_type_name == "photo" or is_image_doc:
                inline_buttons.append([
                    {"text": "🎭 Sticker", "callback_data": f"img_stk:{payload_id}", "style": "primary"},
                    {"text": "📄 PDF", "callback_data": f"pdf_pro_act:one:{payload_id}", "style": "primary"},
                ])
                inline_buttons.append([
                    {"text": "🖼️ Studio", "callback_data": f"img_menu:{payload_id}", "style": "success"},
                    {"text": "📝 Get Text", "callback_data": f"act_ocr:{payload_id}", "style": "success"},
                ])
            elif file_type_name in ("video", "gif"):
                inline_buttons.append([
                    {"text": "🎞️ HD GIF", "callback_data": f"gif_act:{payload_id}", "style": "primary"},
                    {"text": "🎵 Get MP3", "callback_data": f"av_act:mp3:{payload_id}", "style": "success"},
                ])
                inline_buttons.append([
                    {"text": "🌙 Slowed", "callback_data": f"av_act:reverb:{payload_id}", "style": "primary"},
                    {"text": "🔇 Mute", "callback_data": f"av_act:mute:{payload_id}", "style": "primary"},
                ])
            elif file_type_name in ("audio", "voice"):
                inline_buttons.append([
                    {"text": "🌙 Slowed", "callback_data": f"av_act:reverb:{payload_id}", "style": "success"},
                    {"text": "📝 Transcribe", "callback_data": f"act_stt:{payload_id}", "style": "success"},
                ])
                inline_buttons.append([
                    {"text": "🎙️ Voice", "callback_data": f"av_act:voice:{payload_id}", "style": "primary"},
                    {"text": "⚡ Nightcore", "callback_data": f"av_act:nightcore:{payload_id}", "style": "primary"},
                ])
            elif is_pdf_doc:
                inline_buttons.append([
                    {"text": "🔐 Lock", "callback_data": f"pdf_pro_act:lock:{payload_id}", "style": "primary"},
                    {"text": "🔓 Unlock", "callback_data": f"pdf_pro_act:unlock:{payload_id}", "style": "primary"},
                ])
                inline_buttons.append([
                    {"text": "📑 Merge PDF", "callback_data": f"pdf_pro_act:merge:{payload_id}", "style": "success"},
                ])
            elif file_type_name == "sticker" and not (file_obj.get("is_animated") or file_obj.get("is_video")):
                inline_buttons.append([{"text": "🖼️ To PNG", "callback_data": f"st_png:{payload_id}", "style": "success"}])

        if share_deep_link:
            inline_buttons.append([{"text": "📤 Share Link", "switch_inline_query": share_deep_link, "style": "primary"}])
        if payload_id:
            inline_buttons.append([{"text": "🔐 Link Controls", "callback_data": f"vault_menu:{payload_id}", "style": "primary"}])

    custom_emojis = [e for e in entities if e.get("type") == "custom_emoji"]
    if custom_emojis:
        unique_emoji_ids = list(
            dict.fromkeys(e.get("custom_emoji_id") for e in custom_emojis if e.get("custom_emoji_id"))
        )
        if unique_emoji_ids:
            final_message += "<blockquote>💎 <b>Premium Emoji Detected</b></blockquote>\n<blockquote expandable>"
            for idx, eid in enumerate(unique_emoji_ids, 1):
                final_message += f"🆔 Emoji {idx} ID: <code>{html.escape(str(eid))}</code>\n"
            final_message += "</blockquote>\n"
            if len(unique_emoji_ids) == 1:
                c_emo = copy_button("Copy Emoji ID", str(unique_emoji_ids[0]))
                if c_emo:
                    inline_buttons.append([c_emo])

    lookups = [e for e in entities if e.get("type") in ("mention", "url")]
    if lookups:
        await send_chat_action(chat_id, "typing")
        found_profiles = []
        failed_targets = []
        processed_targets = set()

        for ent in lookups:
            if len(processed_targets) >= 5:
                break
            offset = ent["offset"]
            length = ent["length"]
            target = ""
            if ent["type"] == "mention":
                target = extract_utf16_entity(text, offset, length).lower()
            elif ent["type"] == "url":
                raw_url = extract_utf16_entity(text, offset, length)
                if "t.me/" in raw_url:
                    handle = raw_url.split("t.me/", 1)[1].split("/", 1)[0].split("?", 1)[0].lower()
                    if handle and not handle.startswith("+"):
                        target = f"@{handle}"

            if target.startswith("@") and target not in processed_targets:
                processed_targets.add(target)
                res = await tg_api("getChat", {"chat_id": target})
                cached = await database.lookup_user_by_username(target)
                merged = dict(cached or {})
                if res and res.get("ok"):
                    chat_res = res["result"]
                    merged.update({k: v for k, v in chat_res.items() if v is not None})
                    await database.save_user(merged)

                if merged and (merged.get("id") or merged.get("user_id")):
                    ctype = (merged.get("type") or "private").lower()
                    is_bot = merged.get("is_bot")
                    if ctype == "private" and not is_bot:
                        reg_month = await resolve_registration_month(
                            user_id=merged.get("id") or merged.get("user_id"),
                            username=merged.get("username") or target,
                            is_bot=is_bot,
                        )
                        if reg_month:
                            merged["registration_month"] = reg_month
                    found_profiles.append((target, merged))
                else:
                    failed_targets.append(target)

        if len(found_profiles) == 1 and not final_message and not failed_targets:
            _, prof = found_profiles[0]
            card, prof_buttons = format_profile_card("Profile Lookup", prof)
            photo_id = prof.get("photo_id")
            if photo_id:
                await send_chat_action(chat_id, "upload_photo")
                p_res = await tg_api(
                    "sendPhoto",
                    {
                        "chat_id": chat_id,
                        "photo": photo_id,
                        "caption": card,
                        "parse_mode": "HTML",
                        "reply_parameters": reply_params(msg_id),
                        "reply_markup": {"inline_keyboard": prof_buttons},
                    },
                )
                if p_res and p_res.get("ok"):
                    return True
            await send_message(
                chat_id,
                card,
                parse_mode="HTML",
                reply_markup={"inline_keyboard": prof_buttons},
                reply_to_message_id=msg_id,
            )
            return True

        if found_profiles:
            lookup_blocks = []
            for target, prof in found_profiles:
                uid = prof.get("id") or prof.get("user_id")
                full_n = f"{prof.get('first_name', '')} {prof.get('last_name', '')}".strip() or prof.get("title") or target
                ctype = (prof.get("type") or "private").title()
                lang = prof.get("language_code") or "N/A"
                prem_val = prof.get("is_premium")
                prem_str = "✅" if prem_val is True else ("❌" if prem_val is False else "🔒 Private")
                raw_reg = prof.get("registration_month")
                reg_display = raw_reg.strip() if database.is_valid_registration_month(raw_reg) else "Unavailable"
                extra_line = (
                    f"📌 Type: <code>{html.escape(ctype)}</code>"
                    if ctype.lower() != "private"
                    else f"🌐 Lang: <code>{html.escape(str(lang))}</code> • ⭐ Prem: {prem_str}\n📅 Registration: <code>{html.escape(reg_display)}</code>"
                )
                lookup_blocks.append(
                    f"👤 <b>{html.escape(full_n)}</b>\n"
                    f"🆔 ID: <code>{uid}</code> • 🏷️ {html.escape(target)}\n"
                    f"{extra_line}"
                )
                if prof.get("username"):
                    if ctype.lower() == "private":
                        is_bot = target.endswith("bot")
                        btn_label = f"🤖 Start {prof.get('first_name', 'Bot')[:18]}" if is_bot else f"💬 Message {prof.get('first_name', 'User')[:16]}"
                    else:
                        btn_label = "📢 Join Channel" if ctype.lower() == "channel" else "👥 Join Group"
                    inline_buttons.append([{"text": btn_label, "url": f"https://t.me/{prof['username']}", "style": "primary"}])

            final_message += f"<blockquote>🔍 <b>Auto Lookup</b></blockquote>\n<blockquote expandable>" + "\n\n".join(lookup_blocks) + "</blockquote>\n"

        if failed_targets:
            failed_list = ", ".join(f"<code>{html.escape(t)}</code>" for t in failed_targets)
            final_message += (
                f"<blockquote>❌ <b>Not Found:</b> {failed_list}\n"
                f"💡 Use <b>/user</b> or <b>/chat</b> to inspect any private user or group.</blockquote>\n"
            )

    if final_message:
        inline_buttons.append([config.CLOSE_BUTTON])
        await send_message(
            chat_id,
            final_message.strip(),
            parse_mode="HTML",
            reply_markup={"inline_keyboard": inline_buttons},
            reply_to_message_id=msg_id,
        )
        return True

    return False
