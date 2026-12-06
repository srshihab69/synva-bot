import asyncio
import glob
import html
import os
import secrets
import subprocess
import uuid

from core import config, database, mode_manager
from core.telegram_api import (
    answer_callback_query,
    delete_message,
    download_tg_file_bytes,
    edit_message_text,
    format_size,
    send_chat_action,
    send_file_bytes,
    send_message,
)

av_sessions = {}
av_file_cache = {}


def _make_bar(pct: int, width: int = 10) -> str:
    filled = min(width, max(0, round((pct / 100) * width)))
    return f"[{'▓' * filled}{'░' * (width - filled)}]"


def _cache_media_ref(file_id: str, file_type: str) -> str:
    if len(av_file_cache) > 500:
        av_file_cache.clear()
    token = f"av_{secrets.token_hex(4)}"
    av_file_cache[token] = {"fileId": file_id, "fileType": file_type}
    return token


async def _resolve_media_item(key: str) -> dict:
    if not key:
        return None
    if key in av_file_cache:
        return av_file_cache[key]
    return await database.get_media(key)


def _run_ffmpeg_sync(raw_bytes: bytes, action: str) -> tuple:
    try:
        import imageio_ffmpeg
        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return b"", "", "", "FFmpeg engine is unavailable on server."

    uid = uuid.uuid4().hex[:10]
    in_path = f"/tmp/av_in_{uid}.bin"
    out_ext = "mp4" if action == "mute" else ("ogg" if action == "voice" else "mp3")
    out_path = f"/tmp/av_out_{uid}.{out_ext}"

    try:
        with open(in_path, "wb") as f:
            f.write(raw_bytes)

        if action == "mp3":
            cmd = [
                ffmpeg_exe, "-y", "-threads", "2", "-i", in_path, "-vn",
                "-af", "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,alimiter=limit=0.96",
                "-acodec", "libmp3lame", "-b:a", "256k", "-ar", "48000", "-ac", "2", out_path,
            ]
        elif action == "reverb":
            cmd = [
                ffmpeg_exe, "-y", "-threads", "2", "-i", in_path, "-vn",
                "-af", (
                    "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                    "asetrate=48000*0.87,aresample=48000,"
                    "highpass=f=30,lowpass=f=15000,"
                    "aecho=0.65:0.55:45|90|140:0.25|0.18|0.12,"
                    "alimiter=limit=0.95:attack=5:release=50"
                ),
                "-acodec", "libmp3lame", "-b:a", "256k", "-ar", "48000", "-ac", "2", out_path,
            ]
        elif action == "nightcore":
            cmd = [
                ffmpeg_exe, "-y", "-threads", "2", "-i", in_path, "-vn",
                "-af", (
                    "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                    "asetrate=48000*1.15,aresample=48000,"
                    "alimiter=limit=0.95:attack=5:release=50"
                ),
                "-acodec", "libmp3lame", "-b:a", "256k", "-ar", "48000", "-ac", "2", out_path,
            ]
        elif action == "voice":
            cmd = [
                ffmpeg_exe, "-y", "-threads", "2", "-i", in_path, "-vn",
                "-af", "aresample=48000,alimiter=limit=0.95",
                "-c:a", "libopus", "-b:a", "64k", out_path,
            ]
        elif action == "mute":
            cmd = [ffmpeg_exe, "-y", "-threads", "2", "-i", in_path, "-an", "-c:v", "copy", "-movflags", "+faststart", out_path]
        else:
            return b"", "", "", "Unsupported action."

        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=75)
        if action == "mute" and (proc.returncode != 0 or not os.path.exists(out_path) or os.path.getsize(out_path) <= 0):
            cmd_fallback = [
                ffmpeg_exe, "-y", "-threads", "2", "-i", in_path, "-an",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p", "-movflags", "+faststart", out_path,
            ]
            proc = subprocess.run(cmd_fallback, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=75)

        if proc.returncode != 0 or not os.path.exists(out_path):
            err_txt = proc.stderr.decode("utf-8", errors="ignore").lower()
            if "does not contain any stream" in err_txt or "matches no streams" in err_txt:
                return b"", "", "", "This video does not contain an audio track."
            return b"", "", "", "Could not process this media format."

        out_size = os.path.getsize(out_path)
        if out_size <= 0:
            return b"", "", "", "Output file was empty."
        if out_size > config.MAX_UPLOAD_BYTES:
            return b"", "", "", f"Output size exceeds {config.MAX_UPLOAD_MB}MB limit."

        with open(out_path, "rb") as f:
            data = f.read()

        if action == "mute":
            return data, "synva_muted.mp4", "video/mp4", ""
        if action == "voice":
            return data, "synva_voice.ogg", "audio/ogg", ""
        if action == "reverb":
            return data, "synva_slowed_reverb.mp3", "audio/mpeg", ""
        if action == "nightcore":
            return data, "synva_nightcore.mp3", "audio/mpeg", ""
        return data, "synva_audio.mp3", "audio/mpeg", ""
    except subprocess.TimeoutExpired:
        return b"", "", "", "Processing timed out. Try a shorter file."
    except Exception:
        return b"", "", "", "Unexpected error during media processing."
    finally:
        for p in glob.glob(f"/tmp/av_*_{uid}.*"):
            try:
                os.remove(p)
            except Exception:
                pass


def _av_menu_markup(key: str, file_type: str) -> dict:
    if file_type in ("video", "gif"):
        rows = [
            [{"text": "🎵 Extract MP3", "callback_data": f"av_do:mp3:{key}", "style": "success"}],
            [
                {"text": "🌙 Slowed", "callback_data": f"av_do:reverb:{key}", "style": "primary"},
                {"text": "🔇 Mute", "callback_data": f"av_do:mute:{key}", "style": "primary"},
            ],
            [{"text": "❌ Cancel", "callback_data": "av_cancel", "style": "danger"}],
        ]
    else:
        rows = [
            [{"text": "🌙 Slowed + Reverb", "callback_data": f"av_do:reverb:{key}", "style": "success"}],
            [
                {"text": "🎙️ Voice", "callback_data": f"av_do:voice:{key}", "style": "primary"},
                {"text": "⚡ Nightcore", "callback_data": f"av_do:nightcore:{key}", "style": "primary"},
            ],
            [{"text": "❌ Cancel", "callback_data": "av_cancel", "style": "danger"}],
        ]
    return {"inline_keyboard": rows}


def _av_menu_text() -> str:
    return (
        f"<blockquote>🎵 <b>{config.BOT_NAME} • Audio Studio</b></blockquote>\n"
        f"<blockquote>Select an audio effect, MP3 extractor, or mute option for your media file below:</blockquote>"
    )


async def start_audio_studio(chat_id: int, msg_id: int, user_id: int):
    await mode_manager.clear_all_modes(chat_id, user_id)
    res = await send_message(
        chat_id,
        (
            f"<blockquote>🎵 <b>{config.BOT_NAME} • Audio Studio</b></blockquote>\n"
            f"<blockquote>Send any <b>Video, Audio, or Voice</b> (under 20MB) to extract MP3, add studio Slowed+Reverb, or Mute Video!</blockquote>"
        ),
        parse_mode="HTML",
        reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "av_cancel", "style": "danger"}]]},
        reply_to_message_id=msg_id,
    )
    av_sessions[user_id] = {
        "mode": "awaiting_media",
        "prompt_msg_id": res["result"]["message_id"] if (res and res.get("ok")) else None,
    }


async def _process_av_action(chat_id: int, msg_id: int, file_id: str, action: str, reuse_msg_id: int = None):
    labels = {
        "mp3": ("🎵 Extracting MP3...", "upload_voice", "sendAudio", "audio", "🎵 <b>MP3 Audio Extracted</b>"),
        "reverb": ("🌙 Creating Slowed + Reverb...", "upload_voice", "sendAudio", "audio", "🌙 <b>Slowed + Reverb Ready</b>"),
        "nightcore": ("⚡ Creating Nightcore...", "upload_voice", "sendAudio", "audio", "⚡ <b>Nightcore Ready</b>"),
        "voice": ("🎙️ Converting to Voice Note...", "upload_voice", "sendVoice", "voice", "🎙️ <b>Voice Note Ready</b>"),
        "mute": ("🔇 Muting Video...", "upload_video", "sendVideo", "video", "🔇 <b>Muted Video Ready</b>"),
    }
    if action not in labels:
        return
    step_title, chat_act, tg_method, tg_field, done_title = labels[action]

    init_text = f"<blockquote>{step_title}</blockquote>\n<blockquote><code>⠋</code> <code>{_make_bar(20)}</code> <b>20%</b></blockquote>"
    if reuse_msg_id:
        prog_id = reuse_msg_id
        try:
            await edit_message_text(chat_id, prog_id, init_text, parse_mode="HTML")
        except Exception:
            prog_id = None
    else:
        prog_res = await send_message(chat_id, init_text, parse_mode="HTML", reply_to_message_id=msg_id)
        prog_id = prog_res["result"]["message_id"] if (prog_res and prog_res.get("ok")) else None

    stop_anim = asyncio.Event()
    stage = {"pct": 25}

    async def _animate():
        frames = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
        i = 0
        while not stop_anim.is_set() and prog_id:
            try:
                await asyncio.wait_for(stop_anim.wait(), timeout=1.0)
                break
            except asyncio.TimeoutError:
                i += 1
                if stage["pct"] < 85:
                    stage["pct"] = min(85, stage["pct"] + 12)
                f = frames[i % len(frames)]
                try:
                    await edit_message_text(
                        chat_id,
                        prog_id,
                        f"<blockquote>{step_title}</blockquote>\n<blockquote><code>{f}</code> <code>{_make_bar(stage['pct'])}</code> <b>{stage['pct']}%</b></blockquote>",
                        parse_mode="HTML",
                    )
                except Exception:
                    pass

    anim_task = asyncio.create_task(_animate())
    out_bytes = b""
    out_name = ""
    out_mime = ""
    err_reason = ""

    try:
        await send_chat_action(chat_id, chat_act)
        raw = await download_tg_file_bytes(file_id, max_bytes=20 * 1024 * 1024)
        if not raw:
            err_reason = "File exceeds 20MB bot download limit or failed to download."
        else:
            stage["pct"] = 45
            out_bytes, out_name, out_mime, err_reason = await asyncio.to_thread(_run_ffmpeg_sync, raw, action)
    finally:
        stop_anim.set()
        await anim_task

    if not out_bytes:
        err_html = f"<blockquote>❌ <b>Failed</b></blockquote>\n<blockquote>{html.escape(err_reason or 'Could not process media.')}</blockquote>"
        if prog_id:
            await edit_message_text(chat_id, prog_id, err_html, parse_mode="HTML", reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]})
        else:
            await send_message(chat_id, err_html, parse_mode="HTML", reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]}, reply_to_message_id=msg_id)
        return

    if prog_id:
        try:
            await edit_message_text(
                chat_id,
                prog_id,
                f"<blockquote>{done_title}</blockquote>\n<blockquote><code>✓</code> <code>{_make_bar(100)}</code> <b>100%</b></blockquote>",
                parse_mode="HTML",
            )
            await asyncio.sleep(0.25)
            await delete_message(chat_id, prog_id)
        except Exception:
            pass

    await send_file_bytes(
        tg_method,
        tg_field,
        chat_id,
        out_bytes,
        out_name,
        out_mime,
        caption=f"<blockquote>{done_title}</blockquote>\n<blockquote>📦 Size: <code>{html.escape(format_size(len(out_bytes)))}</code></blockquote>",
        reply_to_message_id=None if reuse_msg_id else msg_id,
        reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
    )


async def handle_callback(cq: dict, chat_id: int, msg_id: int, user_id: int, data: str) -> bool:
    if not data.startswith("av_"):
        return False

    if data == "av_cancel":
        av_sessions.pop(user_id, None)
        await answer_callback_query(cq["id"], "❌ Cancelled", show_alert=False)
        try:
            await delete_message(chat_id, msg_id)
        except Exception:
            pass
        return True

    if data.startswith("av_menu:"):
        key = data.split(":", 1)[1]
        item = await _resolve_media_item(key)
        if not item or not item.get("fileId"):
            await answer_callback_query(cq["id"], "⚠️ Media expired. Send it again.", show_alert=True)
            return True
        await answer_callback_query(cq["id"], "", show_alert=False)
        ftype = item.get("fileType") or "audio"
        await send_message(
            chat_id,
            _av_menu_text(),
            parse_mode="HTML",
            reply_markup=_av_menu_markup(key, ftype),
            reply_to_message_id=msg_id,
        )
        return True

    if data.startswith("av_do:") or data.startswith("av_act:"):
        prefix, action, key = data.split(":", 2)
        item = await _resolve_media_item(key)
        if not item or not item.get("fileId"):
            await answer_callback_query(cq["id"], "⚠️ Media expired. Send it again.", show_alert=True)
            return True
        await answer_callback_query(cq["id"], "⏳ Processing...", show_alert=False)
        reuse_id = msg_id if prefix == "av_do" else None
        await _process_av_action(chat_id, msg_id, item["fileId"], action, reuse_msg_id=reuse_id)
        return True

    return False


async def handle_message(chat_id: int, msg: dict, user_id: int, text: str) -> bool:
    if user_id not in av_sessions or av_sessions[user_id].get("mode") != "awaiting_media":
        return False

    msg_id = msg["message_id"]
    fid = ""
    ftype = ""
    fsize = 0

    if msg.get("video"):
        fid = msg["video"]["file_id"]
        fsize = msg["video"].get("file_size") or 0
        ftype = "video"
    elif msg.get("animation"):
        fid = msg["animation"]["file_id"]
        fsize = msg["animation"].get("file_size") or 0
        ftype = "gif"
    elif msg.get("audio"):
        fid = msg["audio"]["file_id"]
        fsize = msg["audio"].get("file_size") or 0
        ftype = "audio"
    elif msg.get("voice"):
        fid = msg["voice"]["file_id"]
        fsize = msg["voice"].get("file_size") or 0
        ftype = "voice"
    elif msg.get("document"):
        mime = str(msg["document"].get("mime_type") or "").lower()
        if mime.startswith("video/") or mime.startswith("audio/"):
            fid = msg["document"]["file_id"]
            fsize = msg["document"].get("file_size") or 0
            ftype = "video" if mime.startswith("video/") else "audio"

    if not fid:
        return False

    if fsize > 20 * 1024 * 1024:
        await send_message(
            chat_id,
            "<blockquote>⚠️ <b>File Too Large!</b></blockquote>\n<blockquote>Telegram allows bots to process files up to <b>20 MB</b>.</blockquote>",
            parse_mode="HTML",
            reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
            reply_to_message_id=msg_id,
        )
        return True

    sess = av_sessions.pop(user_id, None)
    if sess and sess.get("prompt_msg_id"):
        try:
            await delete_message(chat_id, sess["prompt_msg_id"])
        except Exception:
            pass

    key = _cache_media_ref(fid, ftype)
    await send_message(
        chat_id,
        _av_menu_text(),
        parse_mode="HTML",
        reply_markup=_av_menu_markup(key, ftype),
        reply_to_message_id=msg_id,
    )
    return True
