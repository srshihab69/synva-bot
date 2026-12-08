from core import config
from core.telegram_api import delete_message, edit_message_reply_markup, send_message


async def _hide_buttons(chat_id: int, message_id: int):
    if not message_id:
        return
    try:
        await edit_message_reply_markup(chat_id, message_id, {"inline_keyboard": []})
    except Exception:
        pass


async def clear_all_modes(chat_id: int, user_id: int):
    if not user_id:
        return

    from features.ai import chat as ai_chat
    from features.ai import gif as ai_gif
    from features.ai import translator as ai_tr
    from features.ai import voice as ai_voice
    from features.media import audio_studio, image_studio, pdf_maker
    from features.vault import manager as vault_mgr

    ai_sess = ai_chat.ai_sessions.pop((int(chat_id), int(user_id)), None)
    if ai_sess:
        await ai_chat._record_followup_activity(chat_id, user_id, ai_sess, exited=True)
        btn_msg_id = ai_sess.get("header_msg_id") or ai_sess.get("last_btn_msg_id")
        if btn_msg_id:
            await _hide_buttons(chat_id, btn_msg_id)

    tts_sess = ai_voice.tts_sessions.pop(user_id, None)
    if tts_sess and tts_sess.get("prompt_msg_id"):
        try:
            await delete_message(chat_id, tts_sess["prompt_msg_id"])
        except Exception:
            pass

    tr_sess = ai_tr.tr_sessions.pop(user_id, None)
    if tr_sess:
        if tr_sess.get("prompt_msg_id"):
            try:
                await delete_message(chat_id, tr_sess["prompt_msg_id"])
            except Exception:
                pass
        if tr_sess.get("last_btn_msg_id"):
            await ai_tr._keep_only_copy_button(
                chat_id,
                tr_sess["last_btn_msg_id"],
                tr_sess.get("last_copy_btn"),
            )

    gif_sess = ai_gif.gif_sessions.pop(user_id, None)
    if gif_sess and gif_sess.get("prompt_msg_id"):
        try:
            await delete_message(chat_id, gif_sess["prompt_msg_id"])
        except Exception:
            pass

    if user_id in config.pdf_sessions:
        config.pdf_sessions.pop(user_id, None)
        state = pdf_maker.reset_pdf_ui(user_id)
        if state:
            for key in ("prompt_msg_id", "status_msg_id"):
                if state.get(key):
                    try:
                        await delete_message(chat_id, state[key])
                    except Exception:
                        pass

    pdf_pro_sess = pdf_maker.pdf_pro_sessions.pop(user_id, None)
    if pdf_pro_sess:
        for key in ("prompt_msg_id", "status_msg_id"):
            if pdf_pro_sess.get(key):
                try:
                    await delete_message(chat_id, pdf_pro_sess[key])
                except Exception:
                    pass

    img_sess = image_studio.img_sessions.pop(user_id, None)
    if img_sess and img_sess.get("prompt_msg_id"):
        try:
            await delete_message(chat_id, img_sess["prompt_msg_id"])
        except Exception:
            pass

    av_sess = audio_studio.av_sessions.pop(user_id, None)
    if av_sess and av_sess.get("prompt_msg_id"):
        try:
            await delete_message(chat_id, av_sess["prompt_msg_id"])
        except Exception:
            pass

    vault_mgr.pending_inputs.pop(user_id, None)
    vault_mgr.pending_pw_unlock.pop(user_id, None)


def get_active_mode(user_id: int, chat_id: int | None = None) -> str:
    if not user_id:
        return ""

    from features.ai import chat as ai_chat
    from features.ai import gif as ai_gif
    from features.ai import translator as ai_tr
    from features.ai import voice as ai_voice
    from features.media import audio_studio, image_studio, pdf_maker
    from features.vault import manager as vault_mgr

    if chat_id is not None:
        if (int(chat_id), int(user_id)) in ai_chat.ai_sessions:
            return "ai"
    elif any(uid == int(user_id) for _, uid in ai_chat.ai_sessions):
        return "ai"

    if user_id in ai_voice.tts_sessions:
        return "tts"
    if user_id in ai_tr.tr_sessions and ai_tr.tr_sessions[user_id].get("target_lang"):
        return "tr"
    if user_id in ai_gif.gif_sessions:
        return "gif"
    if user_id in config.pdf_sessions:
        return "pdf"
    if user_id in pdf_maker.pdf_pro_sessions:
        return "pdf_pro"
    if user_id in image_studio.img_sessions:
        return "img"
    if user_id in audio_studio.av_sessions:
        return "av"
    if user_id in vault_mgr.pending_inputs or user_id in vault_mgr.pending_pw_unlock:
        return "vault"
    return ""


async def guard_active_mode(chat_id: int, msg_id: int, user_id: int) -> bool:
    mode = get_active_mode(user_id, chat_id=chat_id)
    if not mode:
        return False

    hints = {
        "ai": (f"🤖 <b>{config.AI_NAME} Active</b>\nSend text, voice, photo, or code file, or tap Exit.", "ais_ai_exit", "❌ Exit AI Chat"),
        "tts": (f"🎙️ <b>{config.VOICE_NAME} Active</b>\nSend text to generate voice, or tap Cancel.", "ais_tts_cancel", "❌ Cancel"),
        "tr": ("🌐 <b>Translator Active</b>\nSend text to translate, or tap Cancel.", "ais_tr_cancel", "❌ Cancel"),
        "gif": ("🎞️ <b>GIF Studio Active</b>\nSend a video under 20MB, or tap Cancel.", "ais_gif_cancel", "❌ Cancel"),
        "pdf": ("📄 <b>PDF Mode Active</b>\nSend photos to merge, or tap Cancel.", "cancel_pdf", "❌ Cancel"),
        "pdf_pro": ("📑 <b>Pro PDF Active</b>\nSend PDF file or password, or tap Cancel.", "pdf_pro_cancel", "❌ Cancel"),
        "img": ("🖼️ <b>Image Studio Active</b>\nSend a photo or KB number, or tap Cancel.", "img_cancel", "❌ Cancel"),
        "av": ("🎵 <b>Audio Studio Active</b>\nSend a video or audio under 20MB, or tap Cancel.", "av_cancel", "❌ Cancel"),
        "vault": ("🔐 <b>Vault Input Active</b>\nSend your input in text, or tap Cancel.", "vault_guest_cancel", "❌ Cancel"),
    }
    msg_txt, cb_data, btn_lbl = hints[mode]
    await send_message(
        chat_id,
        f"<blockquote>{msg_txt}</blockquote>",
        parse_mode="HTML",
        reply_markup={"inline_keyboard": [[{"text": btn_lbl, "callback_data": cb_data, "style": "danger"}]]},
        reply_to_message_id=msg_id,
    )
    return True
