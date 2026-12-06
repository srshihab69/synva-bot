import asyncio
import html
import io
import os
import subprocess
import tempfile

import edge_tts
from gtts import gTTS

from core import config, mode_manager
from core.telegram_api import (
    answer_callback_query,
    delete_message,
    edit_message_reply_markup,
    edit_message_text,
    send_chat_action,
    send_file_bytes,
    send_message,
)
from features.ai import limit
from features.ai.translator import translate_text_pro

tts_sessions = {}

TTS_MAIN_KEYS = ("bn", "en", "hi", "ar")

TTS_LANGS = {
    "bn": {
        "label": "🇧🇩 Bangla",
        "name": "Bangla",
        "fallback": "bn",
        "voices": [
            {"id": "bn_1", "label": "👩 নবনিতা (স্বাভাবিক)", "voice": "bn-BD-NabanitaNeural", "rate": "+0%", "pitch": "+0Hz", "style": "success"},
            {"id": "bn_2", "label": "👨 প্রদীপ (স্বাভাবিক)", "voice": "bn-BD-PradeepNeural", "rate": "+0%", "pitch": "+0Hz", "style": "primary"},
            {"id": "bn_3", "label": "🌸 তানিশা (মিষ্টি কন্ঠ)", "voice": "bn-IN-TanishaaNeural", "rate": "-2%", "pitch": "+0Hz", "style": "success"},
            {"id": "bn_4", "label": "🎙️ ভাস্কর (রেডিও/নিউজ)", "voice": "bn-IN-BashkarNeural", "rate": "+2%", "pitch": "+0Hz", "style": "primary"},
            {"id": "bn_5", "label": "📻 নবনিতা (সংবাদ পাঠ)", "voice": "bn-BD-NabanitaNeural", "rate": "+4%", "pitch": "+0Hz", "style": "success"},
            {"id": "bn_6", "label": "🎧 প্রদীপ (পডকাস্ট)", "voice": "bn-BD-PradeepNeural", "rate": "-3%", "pitch": "+0Hz", "style": "primary"},
            {"id": "bn_7", "label": "🌙 তানিশা (গল্পের আসর)", "voice": "bn-IN-TanishaaNeural", "rate": "-5%", "pitch": "+0Hz", "style": "success"},
            {"id": "bn_8", "label": "📢 ভাস্কর (উপস্থাপনা)", "voice": "bn-IN-BashkarNeural", "rate": "+0%", "pitch": "+0Hz", "style": "primary"},
        ],
    },
    "en": {
        "label": "🇺🇸 English",
        "name": "English",
        "fallback": "en",
        "voices": [
            {"id": "en_1", "label": "👩 Jenny (US Female)", "voice": "en-US-JennyNeural", "rate": "+0%", "pitch": "+0Hz", "style": "success"},
            {"id": "en_2", "label": "👨 Guy (US Male)", "voice": "en-US-GuyNeural", "rate": "+0%", "pitch": "+0Hz", "style": "primary"},
            {"id": "en_3", "label": "🇬🇧 Sonia (UK Female)", "voice": "en-GB-SoniaNeural", "rate": "+0%", "pitch": "+0Hz", "style": "success"},
            {"id": "en_4", "label": "🇬🇧 Ryan (UK Male)", "voice": "en-GB-RyanNeural", "rate": "+0%", "pitch": "+0Hz", "style": "primary"},
            {"id": "en_5", "label": "🇦🇺 Natasha (Aussie)", "voice": "en-AU-NatashaNeural", "rate": "+0%", "pitch": "+0Hz", "style": "success"},
            {"id": "en_6", "label": "🇮🇳 Neerja (Indian)", "voice": "en-IN-NeerjaNeural", "rate": "+0%", "pitch": "+0Hz", "style": "primary"},
        ],
    },
    "hi": {
        "label": "🇮🇳 Hindi",
        "name": "Hindi",
        "fallback": "hi",
        "voices": [
            {"id": "hi_1", "label": "👩 Swara (Natural)", "voice": "hi-IN-SwaraNeural", "rate": "+0%", "pitch": "+0Hz", "style": "success"},
            {"id": "hi_2", "label": "👨 Madhur (Clear)", "voice": "hi-IN-MadhurNeural", "rate": "+0%", "pitch": "+0Hz", "style": "primary"},
            {"id": "hi_3", "label": "📻 Swara (News)", "voice": "hi-IN-SwaraNeural", "rate": "+3%", "pitch": "+0Hz", "style": "success"},
            {"id": "hi_4", "label": "🌙 Madhur (Story)", "voice": "hi-IN-MadhurNeural", "rate": "-4%", "pitch": "+0Hz", "style": "primary"},
        ],
    },
    "ar": {
        "label": "🇸🇦 Arabic",
        "name": "Arabic",
        "fallback": "ar",
        "voices": [
            {"id": "ar_1", "label": "👩 Zariyah (Saudi)", "voice": "ar-SA-ZariyahNeural", "rate": "+0%", "pitch": "+0Hz", "style": "success"},
            {"id": "ar_2", "label": "👨 Hamed (Saudi)", "voice": "ar-SA-HamedNeural", "rate": "+0%", "pitch": "+0Hz", "style": "primary"},
            {"id": "ar_3", "label": "🇪🇬 Salma (Egypt)", "voice": "ar-EG-SalmaNeural", "rate": "+0%", "pitch": "+0Hz", "style": "success"},
            {"id": "ar_4", "label": "🇪🇬 Shakir (Egypt)", "voice": "ar-EG-ShakirNeural", "rate": "+0%", "pitch": "+0Hz", "style": "primary"},
        ],
    },
    "ur": {
        "label": "🇵🇰 Urdu",
        "name": "Urdu",
        "fallback": "ur",
        "voices": [
            {"id": "ur_1", "label": "👩 Uzma (Natural)", "voice": "ur-PK-UzmaNeural", "rate": "+0%", "pitch": "+0Hz", "style": "success"},
            {"id": "ur_2", "label": "👨 Asad (Natural)", "voice": "ur-PK-AsadNeural", "rate": "+0%", "pitch": "+0Hz", "style": "primary"},
        ],
    },
    "es": {
        "label": "🇪🇸 Spanish",
        "name": "Spanish",
        "fallback": "es",
        "voices": [
            {"id": "es_1", "label": "👩 Elvira (Spain)", "voice": "es-ES-ElviraNeural", "rate": "+0%", "pitch": "+0Hz", "style": "success"},
            {"id": "es_2", "label": "👨 Alvaro (Spain)", "voice": "es-ES-AlvaroNeural", "rate": "+0%", "pitch": "+0Hz", "style": "primary"},
            {"id": "es_3", "label": "🇲🇽 Dalia (Mexico)", "voice": "es-MX-DaliaNeural", "rate": "+0%", "pitch": "+0Hz", "style": "success"},
            {"id": "es_4", "label": "🇲🇽 Jorge (Mexico)", "voice": "es-MX-JorgeNeural", "rate": "+0%", "pitch": "+0Hz", "style": "primary"},
        ],
    },
    "fr": {
        "label": "🇫🇷 French",
        "name": "French",
        "fallback": "fr",
        "voices": [
            {"id": "fr_1", "label": "👩 Denise (Paris)", "voice": "fr-FR-DeniseNeural", "rate": "+0%", "pitch": "+0Hz", "style": "success"},
            {"id": "fr_2", "label": "👨 Henri (Paris)", "voice": "fr-FR-HenriNeural", "rate": "+0%", "pitch": "+0Hz", "style": "primary"},
        ],
    },
    "de": {
        "label": "🇩🇪 German",
        "name": "German",
        "fallback": "de",
        "voices": [
            {"id": "de_1", "label": "👩 Katja (Berlin)", "voice": "de-DE-KatjaNeural", "rate": "+0%", "pitch": "+0Hz", "style": "success"},
            {"id": "de_2", "label": "👨 Conrad (Berlin)", "voice": "de-DE-ConradNeural", "rate": "+0%", "pitch": "+0Hz", "style": "primary"},
        ],
    },
    "ja": {
        "label": "🇯🇵 Japanese",
        "name": "Japanese",
        "fallback": "ja",
        "voices": [
            {"id": "ja_1", "label": "👩 Nanami (Tokyo)", "voice": "ja-JP-NanamiNeural", "rate": "+0%", "pitch": "+0Hz", "style": "success"},
            {"id": "ja_2", "label": "👨 Keita (Tokyo)", "voice": "ja-JP-KeitaNeural", "rate": "+0%", "pitch": "+0Hz", "style": "primary"},
        ],
    },
    "ko": {
        "label": "🇰🇷 Korean",
        "name": "Korean",
        "fallback": "ko",
        "voices": [
            {"id": "ko_1", "label": "👩 SunHi (Seoul)", "voice": "ko-KR-SunHiNeural", "rate": "+0%", "pitch": "+0Hz", "style": "success"},
            {"id": "ko_2", "label": "👨 InJoon (Seoul)", "voice": "ko-KR-InJoonNeural", "rate": "+0%", "pitch": "+0Hz", "style": "primary"},
        ],
    },
    "pt": {
        "label": "🇵🇹 Portuguese",
        "name": "Portuguese",
        "fallback": "pt",
        "voices": [
            {"id": "pt_1", "label": "👩 Francisca (Brazil)", "voice": "pt-BR-FranciscaNeural", "rate": "+0%", "pitch": "+0Hz", "style": "success"},
            {"id": "pt_2", "label": "👨 Antonio (Brazil)", "voice": "pt-BR-AntonioNeural", "rate": "+0%", "pitch": "+0Hz", "style": "primary"},
            {"id": "pt_3", "label": "🇵🇹 Raquel (Portugal)", "voice": "pt-PT-RaquelNeural", "rate": "+0%", "pitch": "+0Hz", "style": "success"},
        ],
    },
    "ru": {
        "label": "🇷🇺 Russian",
        "name": "Russian",
        "fallback": "ru",
        "voices": [
            {"id": "ru_1", "label": "👩 Svetlana (Moscow)", "voice": "ru-RU-SvetlanaNeural", "rate": "+0%", "pitch": "+0Hz", "style": "success"},
            {"id": "ru_2", "label": "👨 Dmitry (Moscow)", "voice": "ru-RU-DmitryNeural", "rate": "+0%", "pitch": "+0Hz", "style": "primary"},
        ],
    },
    "it": {
        "label": "🇮🇹 Italian",
        "name": "Italian",
        "fallback": "it",
        "voices": [
            {"id": "it_1", "label": "👩 Elsa (Rome)", "voice": "it-IT-ElsaNeural", "rate": "+0%", "pitch": "+0Hz", "style": "success"},
            {"id": "it_2", "label": "👨 Diego (Rome)", "voice": "it-IT-DiegoNeural", "rate": "+0%", "pitch": "+0Hz", "style": "primary"},
        ],
    },
    "tr": {
        "label": "🇹🇷 Turkish",
        "name": "Turkish",
        "fallback": "tr",
        "voices": [
            {"id": "tr_1", "label": "👩 Emel (Istanbul)", "voice": "tr-TR-EmelNeural", "rate": "+0%", "pitch": "+0Hz", "style": "success"},
            {"id": "tr_2", "label": "👨 Ahmet (Istanbul)", "voice": "tr-TR-AhmetNeural", "rate": "+0%", "pitch": "+0Hz", "style": "primary"},
        ],
    },
    "id": {
        "label": "🇮🇩 Indonesian",
        "name": "Indonesian",
        "fallback": "id",
        "voices": [
            {"id": "id_1", "label": "👩 Gadis (Jakarta)", "voice": "id-ID-GadisNeural", "rate": "+0%", "pitch": "+0Hz", "style": "success"},
            {"id": "id_2", "label": "👨 Ardi (Jakarta)", "voice": "id-ID-ArdiNeural", "rate": "+0%", "pitch": "+0Hz", "style": "primary"},
        ],
    },
    "th": {
        "label": "🇹🇭 Thai",
        "name": "Thai",
        "fallback": "th",
        "voices": [
            {"id": "th_1", "label": "👩 Premwadee (Bangkok)", "voice": "th-TH-PremwadeeNeural", "rate": "+0%", "pitch": "+0Hz", "style": "success"},
            {"id": "th_2", "label": "👨 Niwat (Bangkok)", "voice": "th-TH-NiwatNeural", "rate": "+0%", "pitch": "+0Hz", "style": "primary"},
        ],
    },
    "vi": {
        "label": "🇻🇳 Vietnamese",
        "name": "Vietnamese",
        "fallback": "vi",
        "voices": [
            {"id": "vi_1", "label": "👩 HoaiMy (Hanoi)", "voice": "vi-VN-HoaiMyNeural", "rate": "+0%", "pitch": "+0Hz", "style": "success"},
            {"id": "vi_2", "label": "👨 NamMinh (Hanoi)", "voice": "vi-VN-NamMinhNeural", "rate": "+0%", "pitch": "+0Hz", "style": "primary"},
        ],
    },
    "zh-CN": {
        "label": "🇨🇳 Chinese",
        "name": "Chinese",
        "fallback": "zh-CN",
        "voices": [
            {"id": "zh_1", "label": "👩 Xiaoxiao (Beijing)", "voice": "zh-CN-XiaoxiaoNeural", "rate": "+0%", "pitch": "+0Hz", "style": "success"},
            {"id": "zh_2", "label": "👨 Yunxi (Beijing)", "voice": "zh-CN-YunxiNeural", "rate": "+0%", "pitch": "+0Hz", "style": "primary"},
        ],
    },
    "fa": {
        "label": "🇮🇷 Persian",
        "name": "Persian",
        "fallback": "fa",
        "voices": [
            {"id": "fa_1", "label": "👩 Dilara (Tehran)", "voice": "fa-IR-DilaraNeural", "rate": "+0%", "pitch": "+0Hz", "style": "success"},
            {"id": "fa_2", "label": "👨 Farid (Tehran)", "voice": "fa-IR-FaridNeural", "rate": "+0%", "pitch": "+0Hz", "style": "primary"},
        ],
    },
    "ms": {
        "label": "🇲🇾 Malay",
        "name": "Malay",
        "fallback": "ms",
        "voices": [
            {"id": "ms_1", "label": "👩 Yasmin (KL)", "voice": "ms-MY-YasminNeural", "rate": "+0%", "pitch": "+0Hz", "style": "success"},
            {"id": "ms_2", "label": "👨 Osman (KL)", "voice": "ms-MY-OsmanNeural", "rate": "+0%", "pitch": "+0Hz", "style": "primary"},
        ],
    },
}

ALL_LANG_KEYS = list(TTS_LANGS.keys())


def _has_bengali(text: str) -> bool:
    return any("\u0980" <= ch <= "\u09FF" for ch in text)


def _has_hindi(text: str) -> bool:
    return any("\u0900" <= ch <= "\u097F" for ch in text)


def _has_arabic(text: str) -> bool:
    return any("\u0600" <= ch <= "\u06FF" for ch in text)


def _has_japanese(text: str) -> bool:
    return any(("\u3040" <= ch <= "\u30FF") or ("\u4E00" <= ch <= "\u9FFF") for ch in text)


def _has_korean(text: str) -> bool:
    return any("\uAC00" <= ch <= "\uD7AF" for ch in text)


def _has_chinese(text: str) -> bool:
    return any("\u4E00" <= ch <= "\u9FFF" for ch in text)


def _has_russian(text: str) -> bool:
    return any("\u0400" <= ch <= "\u04FF" for ch in text)


def _has_thai(text: str) -> bool:
    return any("\u0E00" <= ch <= "\u0E7F" for ch in text)


def _detect_text_lang(text: str, preferred_lang: str) -> str:
    if _has_bengali(text):
        return "bn"
    if _has_hindi(text):
        return "hi"
    if _has_arabic(text):
        return "ur" if preferred_lang == "ur" else ("fa" if preferred_lang == "fa" else "ar")
    if _has_korean(text):
        return "ko"
    if _has_japanese(text):
        return "ja"
    if _has_chinese(text):
        return "zh-CN"
    if _has_russian(text):
        return "ru"
    if _has_thai(text):
        return "th"
    return "en"


def _make_bar(pct: int, width: int = 10) -> str:
    filled = min(width, max(0, round((pct / 100) * width)))
    return f"[{'▓' * filled}{'░' * (width - filled)}]"


async def _hide_buttons(chat_id: int, message_id: int):
    if not message_id:
        return
    try:
        await edit_message_reply_markup(chat_id, message_id, {"inline_keyboard": []})
    except Exception:
        pass


def _apply_studio_audio_mastering(raw_audio: bytes) -> bytes:
    try:
        import imageio_ffmpeg
        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        if not ffmpeg_exe or not os.path.exists(ffmpeg_exe):
            return raw_audio
    except Exception:
        return raw_audio

    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as in_f, \
         tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as out_f:
        in_path = in_f.name
        out_path = out_f.name
        in_f.write(raw_audio)

    try:
        cmd = [
            ffmpeg_exe, "-y", "-threads", "2", "-i", in_path,
            "-af", "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,alimiter=limit=0.96",
            "-acodec", "libmp3lame", "-b:a", "192k", "-ar", "48000", "-ac", "2",
            out_path,
        ]
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20)
        if proc.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 1000:
            with open(out_path, "rb") as f:
                return f.read()
    except Exception:
        pass
    finally:
        for p in (in_path, out_path):
            try:
                os.remove(p)
            except Exception:
                pass
    return raw_audio


async def synthesize_voice(text: str, preferred_lang: str, style_idx: int = 0) -> tuple:
    pref_key = preferred_lang if preferred_lang in TTS_LANGS else "bn"
    detected_lang = _detect_text_lang(text, pref_key)
    pref_cfg = TTS_LANGS[pref_key]
    voice_cfg = pref_cfg["voices"][style_idx % len(pref_cfg["voices"])]
    fallback_lang = pref_cfg["fallback"]
    spoken_text = text
    spoken_lang_name = pref_cfg["name"]

    if detected_lang != pref_key:
        translated, _ = await translate_text_pro(text[:1200], fallback_lang)
        if translated:
            spoken_text = translated
        else:
            det_key = detected_lang if detected_lang in TTS_LANGS else "en"
            det_cfg = TTS_LANGS[det_key]
            chosen = det_cfg["voices"][style_idx % len(det_cfg["voices"])]
            voice_cfg = {
                "label": voice_cfg["label"],
                "voice": chosen["voice"],
                "rate": chosen.get("rate", "+0%"),
                "pitch": "+0Hz",
            }
            fallback_lang = det_cfg["fallback"]
            spoken_lang_name = det_cfg["name"]

    try:
        comm = edge_tts.Communicate(
            spoken_text[:1400],
            voice_cfg["voice"],
            rate=voice_cfg.get("rate", "+0%"),
            pitch="+0Hz",
        )
        chunks = []
        async for chunk in comm.stream():
            if chunk.get("type") == "audio" and chunk.get("data"):
                chunks.append(chunk["data"])
        raw_audio = b"".join(chunks)
        if raw_audio and len(raw_audio) > 1000:
            final_audio = await asyncio.to_thread(_apply_studio_audio_mastering, raw_audio)
            return final_audio, voice_cfg["label"], spoken_lang_name
    except Exception:
        pass

    try:
        def _gtts():
            tts = gTTS(text=spoken_text[:800], lang=fallback_lang)
            buf = io.BytesIO()
            tts.write_to_fp(buf)
            return buf.getvalue()

        audio_bytes = await asyncio.to_thread(_gtts)
        return audio_bytes, voice_cfg["label"], spoken_lang_name
    except Exception:
        return None, voice_cfg["label"], spoken_lang_name


def _tts_main_lang_markup() -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "🇧🇩 Bangla", "callback_data": "ais_tts_lang:bn", "style": "success"},
                {"text": "🇺🇸 English", "callback_data": "ais_tts_lang:en", "style": "primary"},
            ],
            [
                {"text": "🇮🇳 Hindi", "callback_data": "ais_tts_lang:hi", "style": "primary"},
                {"text": "🇸🇦 Arabic", "callback_data": "ais_tts_lang:ar", "style": "primary"},
            ],
            [
                {"text": "🌐 Explore All 20 Languages", "callback_data": "ais_tts_all:0", "style": "primary"},
            ],
            [
                {"text": "❌ Cancel", "callback_data": "ais_tts_cancel", "style": "danger"},
            ],
        ]
    }


def _tts_all_langs_markup(page: int = 0) -> dict:
    per_page = 10
    start = page * per_page
    subset_keys = ALL_LANG_KEYS[start : start + per_page]
    rows = []
    cur = []
    for k in subset_keys:
        cfg = TTS_LANGS[k]
        btn_style = "success" if k in TTS_MAIN_KEYS else "primary"
        cur.append({"text": cfg["label"], "callback_data": f"ais_tts_lang:{k}", "style": btn_style})
        if len(cur) == 2:
            rows.append(cur)
            cur = []
    if cur:
        rows.append(cur)

    if page == 0:
        rows.append([
            {"text": "🔙 Back", "callback_data": "ais_tts_home", "style": "primary"},
            {"text": "➡️ Next", "callback_data": "ais_tts_all:1", "style": "primary"},
        ])
    else:
        rows.append([
            {"text": "⬅️ Prev", "callback_data": "ais_tts_all:0", "style": "primary"},
            {"text": "🔙 Back", "callback_data": "ais_tts_home", "style": "primary"},
        ])
    rows.append([{"text": "❌ Cancel", "callback_data": "ais_tts_cancel", "style": "danger"}])
    return {"inline_keyboard": rows}


def _tts_styles_markup(lang_code: str, page: int = 0) -> dict:
    cfg = TTS_LANGS.get(lang_code, TTS_LANGS["bn"])
    voices = cfg["voices"]
    per_page = 6
    start = page * per_page
    subset = voices[start : start + per_page]

    rows = []
    cur = []
    for v in subset:
        cur.append({"text": v["label"], "callback_data": f"ais_tts_pick:{lang_code}:{v['id']}", "style": v["style"]})
        if len(cur) == 2:
            rows.append(cur)
            cur = []
    if cur:
        rows.append(cur)

    if len(voices) > per_page:
        if start + per_page < len(voices):
            rows.append([{"text": "✨ More Voices", "callback_data": f"ais_tts_vpage:{lang_code}:{page + 1}", "style": "primary"}])
        else:
            rows.append([{"text": "✨ Prev Voices", "callback_data": f"ais_tts_vpage:{lang_code}:0", "style": "primary"}])

    rows.append([{"text": "🔙 Back", "callback_data": "ais_tts_home", "style": "primary"}])
    rows.append([{"text": "❌ Cancel", "callback_data": "ais_tts_cancel", "style": "danger"}])
    return {"inline_keyboard": rows}


def _tts_ready_markup(lang_code: str) -> dict:
    return {
        "inline_keyboard": [
            [{"text": "🔙 Back", "callback_data": f"ais_tts_styles:{lang_code}", "style": "primary"}],
            [{"text": "❌ Cancel", "callback_data": "ais_tts_cancel", "style": "danger"}],
        ]
    }


def _tts_audio_done_markup() -> dict:
    return {
        "inline_keyboard": [
            [{"text": "🔙 New Voice", "callback_data": "ais_tts_restart", "style": "primary"}],
            [{"text": "❌ Cancel", "callback_data": "ais_tts_voice_cancel", "style": "danger"}],
        ]
    }


async def start_tts_studio(chat_id: int, msg_id: int, user_id: int):
    await mode_manager.clear_all_modes(chat_id, user_id)

    u = await limit.get_usage(user_id)
    limit_line = ""
    if not u["is_admin"]:
        limit_line = f"\n├─ 📊 Daily Voice Limit: <code>{u['tts_used']}/{u['tts_limit']}</code>"

    text = (
        f"<blockquote>🎙️ <b>{config.VOICE_NAME} Studio • 20 Languages</b></blockquote>\n"
        f"<blockquote>┌─ ⚡ Engine: <code>Human Neural Voices (Zero Distortion)</code>\n"
        f"├─ 🌐 Available: <code>20 Languages &amp; Native Accents</code>{limit_line}\n"
        f"└─ 💡 Select your target voice language below to get started:</blockquote>"
    )
    res = await send_message(
        chat_id,
        text,
        parse_mode="HTML",
        reply_markup=_tts_main_lang_markup(),
        reply_to_message_id=msg_id,
    )
    if res and res.get("ok"):
        tts_sessions[user_id] = {"lang": "", "style_idx": 0, "prompt_msg_id": res["result"]["message_id"]}


async def handle_callback(cq: dict, chat_id: int, msg_id: int, user_id: int, data: str) -> bool:
    if not data.startswith("ais_tts_"):
        return False

    if data == "ais_tts_cancel":
        tts_sessions.pop(user_id, None)
        await answer_callback_query(cq["id"], "❌ Voice Studio Closed", show_alert=False)
        try:
            await delete_message(chat_id, msg_id)
        except Exception:
            pass
        await send_message(
            chat_id,
            f"<blockquote>👋 <b>Exited {config.VOICE_NAME}.</b>\nSend <code>/tts</code> anytime to start again!</blockquote>",
            parse_mode="HTML",
            reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
        )
        return True

    if data == "ais_tts_voice_cancel":
        tts_sessions.pop(user_id, None)
        await answer_callback_query(cq["id"], "❌ Voice Studio Closed", show_alert=False)
        await _hide_buttons(chat_id, msg_id)
        await send_message(
            chat_id,
            f"<blockquote>👋 <b>Exited {config.VOICE_NAME}.</b>\nSend <code>/tts</code> anytime to start again!</blockquote>",
            parse_mode="HTML",
            reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
        )
        return True

    if data == "ais_tts_home":
        tts_sessions[user_id] = {"lang": "", "style_idx": 0, "prompt_msg_id": msg_id}
        await answer_callback_query(cq["id"], "", show_alert=False)
        await edit_message_text(
            chat_id,
            msg_id,
            (
                f"<blockquote>🎙️ <b>{config.VOICE_NAME} Studio • 20 Languages</b></blockquote>\n"
                f"<blockquote>Select your target voice language below to get started:</blockquote>"
            ),
            parse_mode="HTML",
            reply_markup=_tts_main_lang_markup(),
        )
        return True

    if data == "ais_tts_restart":
        tts_sessions.pop(user_id, None)
        await answer_callback_query(cq["id"], "", show_alert=False)
        await _hide_buttons(chat_id, msg_id)
        await start_tts_studio(chat_id, None, user_id)
        return True

    if data.startswith("ais_tts_all:"):
        page_str = data.split(":", 1)[1]
        page = int(page_str) if page_str.isdigit() else 0
        await answer_callback_query(cq["id"], "", show_alert=False)
        await edit_message_text(
            chat_id,
            msg_id,
            (
                f"<blockquote>🌐 <b>All Supported Voice Languages ({page + 1}/2)</b></blockquote>\n"
                f"<blockquote>Choose any native neural voice language from the list below:</blockquote>"
            ),
            parse_mode="HTML",
            reply_markup=_tts_all_langs_markup(page=page),
        )
        return True

    if data.startswith("ais_tts_lang:"):
        lang_code = data.split(":", 1)[1]
        if lang_code not in TTS_LANGS:
            return True
        cfg = TTS_LANGS[lang_code]
        await answer_callback_query(cq["id"], f"✅ {cfg['name']}", show_alert=False)
        await edit_message_text(
            chat_id,
            msg_id,
            (
                f"<blockquote>🎙️ <b>{cfg['label']} • Select Human Voice</b></blockquote>\n"
                f"<blockquote>Choose your preferred natural human speaker from the options below:</blockquote>"
            ),
            parse_mode="HTML",
            reply_markup=_tts_styles_markup(lang_code, page=0),
        )
        tts_sessions[user_id] = {"lang": "", "style_idx": 0, "prompt_msg_id": msg_id}
        return True

    if data.startswith("ais_tts_styles:"):
        lang_code = data.split(":", 1)[1]
        if lang_code not in TTS_LANGS:
            return True
        cfg = TTS_LANGS[lang_code]
        await answer_callback_query(cq["id"], "", show_alert=False)
        await edit_message_text(
            chat_id,
            msg_id,
            (
                f"<blockquote>🎙️ <b>{cfg['label']} • Select Human Voice</b></blockquote>\n"
                f"<blockquote>Choose your preferred natural human speaker from the options below:</blockquote>"
            ),
            parse_mode="HTML",
            reply_markup=_tts_styles_markup(lang_code, page=0),
        )
        tts_sessions[user_id] = {"lang": "", "style_idx": 0, "prompt_msg_id": msg_id}
        return True

    if data.startswith("ais_tts_vpage:"):
        _, lang_code, p_str = data.split(":", 2)
        if lang_code not in TTS_LANGS:
            return True
        page = int(p_str) if p_str.isdigit() else 0
        cfg = TTS_LANGS[lang_code]
        await answer_callback_query(cq["id"], "", show_alert=False)
        await edit_message_text(
            chat_id,
            msg_id,
            (
                f"<blockquote>🎙️ <b>{cfg['label']} • Human Voice Styles</b></blockquote>\n"
                f"<blockquote>Choose your preferred natural human speaker from the options below:</blockquote>"
            ),
            parse_mode="HTML",
            reply_markup=_tts_styles_markup(lang_code, page=page),
        )
        return True

    if data.startswith("ais_tts_pick:"):
        _, lang_code, voice_id = data.split(":", 2)
        if lang_code not in TTS_LANGS:
            return True
        cfg = TTS_LANGS[lang_code]
        v_idx = 0
        v_obj = cfg["voices"][0]
        for idx, v in enumerate(cfg["voices"]):
            if v["id"] == voice_id:
                v_idx = idx
                v_obj = v
                break
        await answer_callback_query(cq["id"], f"🎭 {v_obj['label']}", show_alert=False)
        await edit_message_text(
            chat_id,
            msg_id,
            (
                f"<blockquote>🎙️ <b>{config.VOICE_NAME} • Ready to Speak</b></blockquote>\n"
                f"<blockquote>┌─ 🌐 Language: <code>{cfg['name']}</code>\n"
                f"├─ 🎭 Voice: <code>{html.escape(v_obj['label'])}</code>\n"
                f"└─ ✍️ Send any text or message now to create your voice note!</blockquote>"
            ),
            parse_mode="HTML",
            reply_markup=_tts_ready_markup(lang_code),
        )
        tts_sessions[user_id] = {
            "lang": lang_code,
            "style_idx": v_idx,
            "voice_label": v_obj["label"],
            "prompt_msg_id": msg_id,
        }
        return True

    return False


async def handle_message(chat_id: int, msg: dict, user_id: int, text: str) -> bool:
    if user_id not in tts_sessions or not tts_sessions[user_id].get("lang") or not text:
        return False

    msg_id = msg["message_id"]
    sess = tts_sessions[user_id]

    allowed, used, lim = await limit.check_and_consume(user_id, "tts")
    if not allowed:
        await send_message(
            chat_id,
            f"<blockquote>⚠️ <b>Daily Voice Limit Reached ({used}/{lim})</b></blockquote>\n<blockquote>Please come back tomorrow!</blockquote>",
            parse_mode="HTML",
            reply_markup={"inline_keyboard": [_tts_audio_done_markup()["inline_keyboard"][1]]},
            reply_to_message_id=msg_id,
        )
        return True

    old_prompt_id = sess.get("prompt_msg_id")
    sess["prompt_msg_id"] = None
    if old_prompt_id:
        try:
            await delete_message(chat_id, old_prompt_id)
        except Exception:
            pass

    stop_anim = asyncio.Event()
    prog_res = await send_message(
        chat_id,
        (
            f"<blockquote>🎙️ <b>Synthesizing Voice Note...</b></blockquote>\n"
            f"<blockquote><code>⠋</code> <code>{_make_bar(20)}</code> <b>20%</b></blockquote>"
        ),
        parse_mode="HTML",
        reply_to_message_id=msg_id,
    )
    prog_id = prog_res["result"]["message_id"] if (prog_res and prog_res.get("ok")) else None

    async def _animate_tts():
        frames = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
        pcts = [35, 55, 75, 90]
        i = 0
        while not stop_anim.is_set() and prog_id:
            try:
                await asyncio.wait_for(stop_anim.wait(), timeout=0.9)
                break
            except asyncio.TimeoutError:
                p = pcts[min(i, len(pcts) - 1)]
                f = frames[i % len(frames)]
                i += 1
                try:
                    await edit_message_text(
                        chat_id,
                        prog_id,
                        (
                            f"<blockquote>🎙️ <b>Synthesizing Voice Note...</b></blockquote>\n"
                            f"<blockquote><code>{f}</code> <code>{_make_bar(p)}</code> <b>{p}%</b></blockquote>"
                        ),
                        parse_mode="HTML",
                    )
                except Exception:
                    pass

    anim_task = asyncio.create_task(_animate_tts())
    try:
        await send_chat_action(chat_id, "record_voice")
        audio_bytes, style_lbl, spoken_lang = await synthesize_voice(text, sess["lang"], sess["style_idx"])
    finally:
        stop_anim.set()
        await anim_task

    if not audio_bytes:
        err_t = "<blockquote>❌ Could not generate voice for this text. Please try again.</blockquote>"
        if prog_id:
            await edit_message_text(chat_id, prog_id, err_t, parse_mode="HTML", reply_markup=_tts_audio_done_markup())
        else:
            await send_message(chat_id, err_t, parse_mode="HTML", reply_markup=_tts_audio_done_markup(), reply_to_message_id=msg_id)
        return True

    if prog_id:
        try:
            await edit_message_text(
                chat_id,
                prog_id,
                (
                    f"<blockquote>🎙️ <b>Voice Note Ready</b></blockquote>\n"
                    f"<blockquote><code>✓</code> <code>{_make_bar(100)}</code> <b>100%</b></blockquote>"
                ),
                parse_mode="HTML",
            )
            await asyncio.sleep(0.25)
            await delete_message(chat_id, prog_id)
        except Exception:
            pass

    await send_chat_action(chat_id, "upload_voice")
    await send_file_bytes(
        "sendVoice",
        "voice",
        chat_id,
        audio_bytes,
        "synva_voice.mp3",
        "audio/mpeg",
        caption=(
            f"<blockquote>🔊 <b>{config.VOICE_NAME}</b></blockquote>\n"
            f"<blockquote>┌─ 🌐 Language: <code>{html.escape(spoken_lang)}</code>\n"
            f"└─ 🎭 Voice: <code>{html.escape(style_lbl)}</code></blockquote>"
        ),
        reply_to_message_id=msg_id,
        reply_markup=_tts_audio_done_markup(),
    )
    return True
