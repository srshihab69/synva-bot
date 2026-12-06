import asyncio
import html
import re
from urllib.parse import quote

from core import config, mode_manager
from core.telegram_api import (
    answer_callback_query,
    delete_message,
    edit_message_reply_markup,
    edit_message_text,
    get_session,
    send_chat_action,
    send_message,
)
from security.sanitizer import sanitize_ai_output

tr_sessions = {}

TR_LANGS = [
    ("bn", "🇧🇩 Bangla"),
    ("en", "🇺🇸 English"),
    ("hi", "🇮🇳 Hindi"),
    ("ar", "🇸🇦 Arabic"),
    ("ur", "🇵🇰 Urdu"),
    ("es", "🇪🇸 Spanish"),
    ("fr", "🇫🇷 French"),
    ("de", "🇩🇪 German"),
    ("ja", "🇯🇵 Japanese"),
    ("ko", "🇰🇷 Korean"),
    ("pt", "🇵🇹 Portuguese"),
    ("ru", "🇷🇺 Russian"),
    ("it", "🇮🇹 Italian"),
    ("tr", "🇹🇷 Turkish"),
    ("id", "🇮🇩 Indonesian"),
    ("th", "🇹🇭 Thai"),
    ("vi", "🇻🇳 Vietnamese"),
    ("zh-CN", "🇨🇳 Chinese"),
    ("fa", "🇮🇷 Persian"),
    ("ms", "🇲🇾 Malay"),
]

TR_NAME_MAP = {code: label for code, label in TR_LANGS}

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _has_bengali(text: str) -> bool:
    return any("\u0980" <= ch <= "\u09FF" for ch in text)


async def _keep_only_copy_button(chat_id: int, message_id: int, copy_btn: dict = None):
    if not message_id:
        return
    kb = {"inline_keyboard": [[copy_btn]]} if copy_btn else {"inline_keyboard": []}
    try:
        await edit_message_reply_markup(chat_id, message_id, kb)
    except Exception:
        pass


async def translate_text_pro(text: str, target_lang: str = "bn") -> tuple:
    session = get_session()
    hdrs = {"User-Agent": BROWSER_UA, "Accept": "text/html,application/json"}

    if session is not None:
        try:
            m_url = f"https://translate.google.com/m?sl=auto&tl={quote(target_lang)}&q={quote(text[:3000])}"
            async with session.get(m_url, headers=hdrs) as resp:
                if resp.status == 200:
                    body = await resp.text()
                    m = re.search(r'<div[^>]*class="result-container"[^>]*>(.*?)</div>', body, re.DOTALL)
                    if m:
                        cleaned = html.unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip()
                        if cleaned:
                            return cleaned, "auto"
        except Exception:
            pass

        try:
            url1 = (
                f"https://translate.googleapis.com/translate_a/single"
                f"?client=gtx&sl=auto&tl={quote(target_lang)}&dt=t&q={quote(text[:3000])}"
            )
            async with session.get(url1, headers=hdrs) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    if data and data[0]:
                        translated = "".join(seg[0] for seg in data[0] if seg and seg[0])
                        src_lang = data[2] if len(data) > 2 else "auto"
                        if translated:
                            return translated, src_lang
        except Exception:
            pass

        try:
            url2 = (
                f"https://clients5.google.com/translate_a/t"
                f"?client=dict-chrome-ex&sl=auto&tl={quote(target_lang)}&q={quote(text[:3000])}"
            )
            async with session.get(url2, headers=hdrs) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    if isinstance(data, list) and data:
                        first = data[0]
                        if isinstance(first, list) and first:
                            return str(first[0]), str(first[1]) if len(first) > 1 else "auto"
                        if isinstance(first, str):
                            return first, "auto"
        except Exception:
            pass

        try:
            short_q = text[:350]
            while len(short_q.encode("utf-8")) > 440 and len(short_q) > 10:
                short_q = short_q[:-15]
            src_guess = "bn" if _has_bengali(short_q) else "en"
            if src_guess == target_lang:
                src_guess = "en" if target_lang != "en" else "bn"
            url3 = f"https://api.mymemory.translated.net/get?q={quote(short_q)}&langpair={quote(src_guess)}|{quote(target_lang)}"
            async with session.get(url3, headers=hdrs) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    if (data or {}).get("responseStatus") == 200:
                        translated = (data or {}).get("responseData", {}).get("translatedText")
                        if translated and "MYMEMORY WARNING" not in translated.upper():
                            return translated, src_guess
        except Exception:
            pass

    from features.ai.chat import ask_synva_ai

    ai_prompt = (
        f"You are a professional translator for {config.AI_NAME}. Translate the user's text naturally and accurately into language code '{target_lang}'. "
        f"Return ONLY the translated text with no extra notes."
    )
    ai_tr = await ask_synva_ai([{"role": "user", "content": text[:3000]}], ai_prompt)
    if ai_tr:
        return sanitize_ai_output(ai_tr), "AI"
    return None, None


def _tr_main_markup() -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "🇧🇩 Bangla", "callback_data": "ais_tr_lang:bn", "style": "success"},
                {"text": "🇺🇸 English", "callback_data": "ais_tr_lang:en", "style": "primary"},
            ],
            [
                {"text": "🇮🇳 Hindi", "callback_data": "ais_tr_lang:hi", "style": "primary"},
                {"text": "🇸🇦 Arabic", "callback_data": "ais_tr_lang:ar", "style": "primary"},
            ],
            [
                {"text": "🌐 More Languages", "callback_data": "ais_tr_more:0", "style": "primary"},
            ],
            [
                {"text": "❌ Cancel", "callback_data": "ais_tr_cancel", "style": "danger"},
            ],
        ]
    }


def _tr_more_markup(page: int = 0) -> dict:
    per_page = 10
    start = page * per_page
    subset = TR_LANGS[start : start + per_page]
    rows = []
    cur = []
    for code, label in subset:
        cur.append({"text": label, "callback_data": f"ais_tr_lang:{code}", "style": "success" if code in ("bn", "en") else "primary"})
        if len(cur) == 2:
            rows.append(cur)
            cur = []
    if cur:
        rows.append(cur)

    if page == 0:
        rows.append(
            [
                {"text": "🔙 Back", "callback_data": "ais_tr_home", "style": "primary"},
                {"text": "➡️ Next", "callback_data": "ais_tr_more:1", "style": "primary"},
            ]
        )
    else:
        rows.append(
            [
                {"text": "⬅️ Prev", "callback_data": "ais_tr_more:0", "style": "primary"},
                {"text": "🔙 Back", "callback_data": "ais_tr_home", "style": "primary"},
            ]
        )
    rows.append([{"text": "❌ Cancel", "callback_data": "ais_tr_cancel", "style": "danger"}])
    return {"inline_keyboard": rows}


def _tr_ready_markup() -> dict:
    return {
        "inline_keyboard": [
            [{"text": "🔙 Back", "callback_data": "ais_tr_home_new", "style": "primary"}],
            [{"text": "❌ Cancel", "callback_data": "ais_tr_cancel", "style": "danger"}],
        ]
    }


def _tr_result_markup(copy_btn: dict = None) -> dict:
    rows = []
    if copy_btn:
        rows.append([copy_btn])
    rows.append([{"text": "🌐 Switch Language", "callback_data": "ais_tr_change", "style": "primary"}])
    rows.append([{"text": "❌ Cancel", "callback_data": "ais_tr_res_cancel", "style": "danger"}])
    return {"inline_keyboard": rows}


async def _send_translation_result(
    chat_id: int,
    msg_id: int,
    user_id: int,
    source_text: str,
    target_lang: str,
    interactive: bool = False,
):
    await send_chat_action(chat_id, "typing")
    wait_res = await send_message(
        chat_id,
        "<code>⠋</code> <b>Translating.</b>",
        parse_mode="HTML",
        reply_to_message_id=msg_id,
    )
    wait_id = wait_res["result"]["message_id"] if (wait_res and wait_res.get("ok")) else None

    stop_anim = asyncio.Event()

    async def _animate_translating():
        frames = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
        dots = [".", "..", "..."]
        i = 0
        while not stop_anim.is_set() and wait_id:
            try:
                await asyncio.wait_for(stop_anim.wait(), timeout=0.9)
                break
            except asyncio.TimeoutError:
                i += 1
                f = frames[i % len(frames)]
                d = dots[i % len(dots)]
                try:
                    await edit_message_text(chat_id, wait_id, f"<code>{f}</code> <b>Translating{d}</b>", parse_mode="HTML")
                except Exception:
                    pass

    anim_task = asyncio.create_task(_animate_translating())
    try:
        translated, src_lang = await translate_text_pro(source_text[:3000], target_lang)
    finally:
        stop_anim.set()
        await anim_task

    if translated:
        translated = sanitize_ai_output(translated)[:3800]
        if len(translated) <= 256:
            copy_btn = {"text": "Copy", "copy_text": {"text": translated}, "style": "success"}
            body_html = f"<blockquote>{html.escape(translated)}</blockquote>"
        else:
            copy_btn = None
            lang_tag = html.escape(TR_NAME_MAP.get(target_lang, target_lang).split()[-1])
            body_html = f'<pre><code class="language-{lang_tag}">{html.escape(translated)}</code></pre>'

        if interactive:
            kb = _tr_result_markup(copy_btn)
        else:
            rows = []
            if copy_btn:
                rows.append([copy_btn])
            rows.append([config.CLOSE_BUTTON])
            kb = {"inline_keyboard": rows}

        final_html = (
            f"<blockquote>🌐 <b>Translation ({html.escape(str(src_lang))} → {html.escape(target_lang)}) • {config.BOT_NAME}</b></blockquote>\n"
            f"{body_html}"
        )

        if wait_id:
            res = await edit_message_text(chat_id, wait_id, final_html, parse_mode="HTML", reply_markup=kb)
            result_msg_id = wait_id if (res and res.get("ok")) else None
        else:
            res = await send_message(chat_id, final_html, parse_mode="HTML", reply_markup=kb, reply_to_message_id=msg_id)
            result_msg_id = res["result"]["message_id"] if (res and res.get("ok")) else None

        if interactive and user_id in tr_sessions and result_msg_id:
            tr_sessions[user_id]["last_btn_msg_id"] = result_msg_id
            tr_sessions[user_id]["last_copy_btn"] = copy_btn
    else:
        err_html = "<blockquote>❌ Translation failed right now. Please try again.</blockquote>"
        err_kb = {"inline_keyboard": [[config.CLOSE_BUTTON]]}
        if wait_id:
            await edit_message_text(chat_id, wait_id, err_html, parse_mode="HTML", reply_markup=err_kb)
        else:
            await send_message(chat_id, err_html, parse_mode="HTML", reply_markup=err_kb, reply_to_message_id=msg_id)


async def start_tr_studio(chat_id: int, msg_id: int, user_id: int, text: str = "", reply_msg: dict = None):
    await mode_manager.clear_all_modes(chat_id, user_id)

    tokens = text.split(None, 2) if text else []
    r_text = ((reply_msg or {}).get("text") or (reply_msg or {}).get("caption") or "").strip()

    is_lang_token = len(tokens) >= 2 and bool(re.match(r"^(?:[a-zA-Z]{2}|[a-zA-Z]{2}-[a-zA-Z]{2})$", tokens[1]))
    if is_lang_token and (len(tokens) >= 3 or r_text):
        target_lang = tokens[1].lower()
        source_text = tokens[2].strip() if len(tokens) > 2 else r_text
        await _send_translation_result(chat_id, msg_id, user_id, source_text, target_lang, interactive=False)
        return

    inline_text = text.split(None, 1)[1].strip() if text and len(text.split(None, 1)) > 1 else ""
    pending_text = inline_text or r_text

    if pending_text:
        prompt = (
            f"<blockquote>🌐 <b>{config.AI_NAME} Translator</b></blockquote>\n"
            f"<blockquote>📝 <i>{html.escape(pending_text[:120])}</i>\n\n"
            f"Select target language to translate now:</blockquote>"
        )
    else:
        prompt = (
            f"<blockquote>🌐 <b>{config.AI_NAME} Translator</b></blockquote>\n"
            f"<blockquote>Select target language below (20 supported):</blockquote>"
        )

    res = await send_message(
        chat_id,
        prompt,
        parse_mode="HTML",
        reply_markup=_tr_main_markup(),
        reply_to_message_id=msg_id,
    )
    tr_sessions[user_id] = {
        "target_lang": "",
        "pending_text": pending_text[:3000],
        "prompt_msg_id": res["result"]["message_id"] if (res and res.get("ok")) else None,
        "last_btn_msg_id": None,
        "last_copy_btn": None,
    }


async def handle_callback(cq: dict, chat_id: int, msg_id: int, user_id: int, data: str) -> bool:
    if not data.startswith("ais_tr_"):
        return False

    if data == "ais_tr_cancel":
        tr_sessions.pop(user_id, None)
        await answer_callback_query(cq["id"], "❌ Translator Closed", show_alert=False)
        try:
            await delete_message(chat_id, msg_id)
        except Exception:
            pass
        await send_message(
            chat_id,
            f"<blockquote>👋 <b>Exited {config.AI_NAME} Translator.</b>\nSend <code>/tr</code> anytime to start again!</blockquote>",
            parse_mode="HTML",
            reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
        )
        return True

    if data == "ais_tr_res_cancel":
        sess = tr_sessions.pop(user_id, None)
        await answer_callback_query(cq["id"], "❌ Translator Closed", show_alert=False)
        copy_btn = sess.get("last_copy_btn") if sess else None
        await _keep_only_copy_button(chat_id, msg_id, copy_btn)
        if sess and sess.get("last_btn_msg_id") and sess["last_btn_msg_id"] != msg_id:
            await _keep_only_copy_button(chat_id, sess["last_btn_msg_id"], copy_btn)
        await send_message(
            chat_id,
            f"<blockquote>👋 <b>Exited {config.AI_NAME} Translator.</b>\nSend <code>/tr</code> anytime to start again!</blockquote>",
            parse_mode="HTML",
            reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
        )
        return True

    if data == "ais_tr_home":
        sess = tr_sessions.setdefault(
            user_id,
            {"target_lang": "", "pending_text": "", "prompt_msg_id": msg_id, "last_btn_msg_id": None, "last_copy_btn": None},
        )
        sess["target_lang"] = ""
        sess["prompt_msg_id"] = msg_id
        await answer_callback_query(cq["id"], "", show_alert=False)
        await edit_message_text(
            chat_id,
            msg_id,
            f"<blockquote>🌐 <b>{config.AI_NAME} Translator</b></blockquote>\n<blockquote>Select target language below (20 supported):</blockquote>",
            parse_mode="HTML",
            reply_markup=_tr_main_markup(),
        )
        return True

    if data == "ais_tr_home_new":
        await answer_callback_query(cq["id"], "", show_alert=False)
        try:
            await delete_message(chat_id, msg_id)
        except Exception:
            pass
        res = await send_message(
            chat_id,
            f"<blockquote>🌐 <b>{config.AI_NAME} Translator</b></blockquote>\n<blockquote>Select target language below (20 supported):</blockquote>",
            parse_mode="HTML",
            reply_markup=_tr_main_markup(),
        )
        tr_sessions[user_id] = {
            "target_lang": "",
            "pending_text": "",
            "prompt_msg_id": res["result"]["message_id"] if (res and res.get("ok")) else None,
            "last_btn_msg_id": None,
            "last_copy_btn": None,
        }
        return True

    if data == "ais_tr_change":
        sess = tr_sessions.get(user_id) or {}
        copy_btn = sess.get("last_copy_btn")
        await answer_callback_query(cq["id"], "", show_alert=False)
        await _keep_only_copy_button(chat_id, msg_id, copy_btn)
        if sess.get("last_btn_msg_id") and sess["last_btn_msg_id"] != msg_id:
            await _keep_only_copy_button(chat_id, sess["last_btn_msg_id"], copy_btn)
        res = await send_message(
            chat_id,
            f"<blockquote>🌐 <b>{config.AI_NAME} Translator</b></blockquote>\n<blockquote>Select new target language below:</blockquote>",
            parse_mode="HTML",
            reply_markup=_tr_main_markup(),
        )
        tr_sessions[user_id] = {
            "target_lang": "",
            "pending_text": "",
            "prompt_msg_id": res["result"]["message_id"] if (res and res.get("ok")) else None,
            "last_btn_msg_id": None,
            "last_copy_btn": None,
        }
        return True

    if data.startswith("ais_tr_more:"):
        p_str = data.split(":", 1)[1]
        page = 1 if p_str == "1" else 0
        await answer_callback_query(cq["id"], "", show_alert=False)
        await edit_message_text(
            chat_id,
            msg_id,
            f"<blockquote>🌐 <b>All Languages ({page + 1}/2)</b></blockquote>\n<blockquote>Choose any of the 20 languages below:</blockquote>",
            parse_mode="HTML",
            reply_markup=_tr_more_markup(page=page),
        )
        return True

    if data.startswith("ais_tr_lang:"):
        lang_code = data.split(":", 1)[1]
        sess = tr_sessions.get(user_id) or {
            "target_lang": "",
            "pending_text": "",
            "prompt_msg_id": None,
            "last_btn_msg_id": None,
            "last_copy_btn": None,
        }
        pending = sess.get("pending_text") or ""
        try:
            await delete_message(chat_id, msg_id)
        except Exception:
            pass
        if pending:
            tr_sessions.pop(user_id, None)
            await answer_callback_query(cq["id"], "🌐 Translating...", show_alert=False)
            await _send_translation_result(chat_id, None, user_id, pending, lang_code, interactive=False)
            return True

        lang_label = TR_NAME_MAP.get(lang_code, lang_code.upper())
        await answer_callback_query(cq["id"], f"✅ {lang_label}", show_alert=False)
        res = await send_message(
            chat_id,
            (
                f"<blockquote>🌐 <b>Translator Ready • {html.escape(lang_label)}</b></blockquote>\n"
                f"<blockquote>✍️ Send any text now to translate into <b>{html.escape(lang_label)}</b>!</blockquote>"
            ),
            parse_mode="HTML",
            reply_markup=_tr_ready_markup(),
        )
        tr_sessions[user_id] = {
            "target_lang": lang_code,
            "pending_text": "",
            "prompt_msg_id": res["result"]["message_id"] if (res and res.get("ok")) else None,
            "last_btn_msg_id": sess.get("last_btn_msg_id"),
            "last_copy_btn": sess.get("last_copy_btn"),
        }
        return True

    return False


async def handle_message(chat_id: int, msg: dict, user_id: int, text: str) -> bool:
    if user_id not in tr_sessions or not tr_sessions[user_id].get("target_lang") or not text:
        return False
    sess = tr_sessions[user_id]
    if sess.get("prompt_msg_id"):
        try:
            await delete_message(chat_id, sess["prompt_msg_id"])
        except Exception:
            pass
        sess["prompt_msg_id"] = None
    if sess.get("last_btn_msg_id"):
        await _keep_only_copy_button(chat_id, sess["last_btn_msg_id"], sess.get("last_copy_btn"))
        sess["last_btn_msg_id"] = None
        sess["last_copy_btn"] = None
    await _send_translation_result(chat_id, msg["message_id"], user_id, text, sess["target_lang"], interactive=True)
    return True
