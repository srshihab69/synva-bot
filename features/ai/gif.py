import asyncio
import glob
import html
import os
import subprocess
import uuid

from core import config, mode_manager
from core.telegram_api import (
    answer_callback_query,
    delete_message,
    download_tg_file_bytes,
    edit_message_text,
    send_chat_action,
    send_file_bytes,
    send_message,
)

gif_sessions = {}


def _make_bar(pct: int, width: int = 10) -> str:
    filled = min(width, max(0, round((pct / 100) * width)))
    return f"[{'▓' * filled}{'░' * (width - filled)}]"


def _convert_video_sync(video_bytes: bytes, mode: str) -> tuple:
    try:
        import imageio_ffmpeg
        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return b"", "Video engine (imageio-ffmpeg) is not installed on server."

    uid = uuid.uuid4().hex[:10]
    in_path = f"/tmp/gif_in_{uid}.mp4"
    out_ext = "gif" if mode == "gif" else "mp4"
    out_path = f"/tmp/gif_out_{uid}.{out_ext}"
    try:
        with open(in_path, "wb") as f:
            f.write(video_bytes)

        if mode == "gif":
            cmd = [
                ffmpeg_exe,
                "-y",
                "-threads",
                "2",
                "-t",
                "10",
                "-i",
                in_path,
                "-vf",
                "fps=12,scale='min(540,iw)':-1:flags=lanczos,split[s0][s1];[s0]palettegen=stats_mode=diff[p];[s1][p]paletteuse=dither=bayer:bayer_scale=3",
                "-loop",
                "0",
                out_path,
            ]
        else:
            cmd = [
                ffmpeg_exe,
                "-y",
                "-threads",
                "2",
                "-t",
                "20",
                "-i",
                in_path,
                "-an",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "20",
                "-vf",
                "scale='min(1280,iw)':-2",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                out_path,
            ]
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=75)
        if proc.returncode != 0 or not os.path.exists(out_path):
            return b"", "Video format unsupported or conversion failed."
        out_size = os.path.getsize(out_path)
        if out_size <= 0:
            return b"", "Generated GIF file was empty."
        if out_size > config.MAX_UPLOAD_BYTES:
            return b"", f"Output size ({out_size // (1024 * 1024)}MB) exceeds {config.MAX_UPLOAD_MB}MB limit. Choose HD Animation or a shorter clip."
        with open(out_path, "rb") as f:
            return f.read(), ""
    except subprocess.TimeoutExpired:
        return b"", "Conversion took too long. Try HD Animation or send a shorter clip (under 10s)."
    except Exception:
        return b"", "Unexpected error during video conversion."
    finally:
        for p in glob.glob(f"/tmp/gif_*_{uid}.*"):
            try:
                os.remove(p)
            except Exception:
                pass


async def start_gif_studio(chat_id: int, msg_id: int, user_id: int, msg: dict = None):
    await mode_manager.clear_all_modes(chat_id, user_id)

    msg = msg or {}
    target_m = msg if (msg.get("video") or msg.get("animation")) else (msg.get("reply_to_message") or {})
    v_obj = target_m.get("video") or target_m.get("animation")
    if v_obj and v_obj.get("file_id"):
        fsize = v_obj.get("file_size") or 0
        if fsize > 20 * 1024 * 1024:
            await send_message(
                chat_id,
                "<blockquote>⚠️ <b>Video Too Large!</b></blockquote>\n<blockquote>Telegram allows bots to process videos up to <b>20 MB</b>. Please send a smaller clip.</blockquote>",
                parse_mode="HTML",
                reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
                reply_to_message_id=msg_id,
            )
            return
        res = await send_message(
            chat_id,
            (
                f"<blockquote>🎞️ <b>{config.BOT_NAME} • HD GIF Studio</b></blockquote>\n"
                f"<blockquote>Select your preferred GIF output format below:</blockquote>"
            ),
            parse_mode="HTML",
            reply_markup={
                "inline_keyboard": [
                    [{"text": "🎬 HD Animation", "callback_data": "ais_gif_go:mp4", "style": "success"}],
                    [{"text": "🖼️ Classic GIF", "callback_data": "ais_gif_go:gif", "style": "primary"}],
                    [{"text": "❌ Cancel", "callback_data": "ais_gif_cancel", "style": "danger"}],
                ]
            },
            reply_to_message_id=msg_id,
        )
        gif_sessions[user_id] = {
            "file_id": v_obj["file_id"],
            "duration": v_obj.get("duration") or 0,
            "prompt_msg_id": res["result"]["message_id"] if (res and res.get("ok")) else None,
        }
        return

    res = await send_message(
        chat_id,
        (
            f"<blockquote>🎞️ <b>{config.BOT_NAME} • Video to GIF</b></blockquote>\n"
            f"<blockquote>Send any video (under 20MB) now to convert it into an HD GIF!</blockquote>"
        ),
        parse_mode="HTML",
        reply_markup={"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "ais_gif_cancel", "style": "danger"}]]},
        reply_to_message_id=msg_id,
    )
    gif_sessions[user_id] = {
        "awaiting_video": True,
        "prompt_msg_id": res["result"]["message_id"] if (res and res.get("ok")) else None,
    }


async def handle_callback(cq: dict, chat_id: int, msg_id: int, user_id: int, data: str) -> bool:
    if not data.startswith("ais_gif_"):
        return False

    if data == "ais_gif_cancel":
        gif_sessions.pop(user_id, None)
        await answer_callback_query(cq["id"], "❌ Cancelled", show_alert=False)
        try:
            await delete_message(chat_id, msg_id)
        except Exception:
            pass
        return True

    if data.startswith("ais_gif_go:"):
        mode = data.split(":", 1)[1]
        sess = gif_sessions.pop(user_id, None)
        if not sess or not sess.get("file_id"):
            await answer_callback_query(cq["id"], "⚠️ Video expired. Send /gif again.", show_alert=True)
            return True
        await answer_callback_query(cq["id"], "🎞️ Starting conversion...", show_alert=False)

        stop_anim = asyncio.Event()
        stage = {"pct": 15, "label": "Downloading video..."}

        async def _animate_gif():
            frames = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
            i = 0
            while not stop_anim.is_set():
                try:
                    await asyncio.wait_for(stop_anim.wait(), timeout=1.1)
                    break
                except asyncio.TimeoutError:
                    i += 1
                    if stage["pct"] < 85 and stage["label"].startswith("Converting"):
                        stage["pct"] = min(85, stage["pct"] + 8)
                    f = frames[i % len(frames)]
                    try:
                        await edit_message_text(
                            chat_id,
                            msg_id,
                            (
                                f"<blockquote>🎞️ <b>HD GIF Progress</b></blockquote>\n"
                                f"<blockquote><code>{f}</code> {html.escape(stage['label'])}\n"
                                f"<code>{_make_bar(stage['pct'])}</code> <b>{stage['pct']}%</b></blockquote>"
                            ),
                            parse_mode="HTML",
                        )
                    except Exception:
                        pass

        try:
            await edit_message_text(
                chat_id,
                msg_id,
                (
                    f"<blockquote>🎞️ <b>HD GIF Progress</b></blockquote>\n"
                    f"<blockquote><code>⠋</code> Downloading video...\n"
                    f"<code>{_make_bar(15)}</code> <b>15%</b></blockquote>"
                ),
                parse_mode="HTML",
            )
        except Exception:
            pass

        anim_task = asyncio.create_task(_animate_gif())
        err_reason = ""
        out_bytes = b""
        try:
            await send_chat_action(chat_id, "upload_video")
            raw = await download_tg_file_bytes(sess["file_id"], max_bytes=20 * 1024 * 1024)
            if not raw:
                err_reason = "Video is larger than 20MB or failed to download from Telegram."
            else:
                stage["pct"] = 40
                stage["label"] = "Converting to HD GIF..."
                out_bytes, err_reason = await asyncio.to_thread(_convert_video_sync, raw, mode)
        finally:
            stop_anim.set()
            await anim_task

        if not out_bytes:
            await edit_message_text(
                chat_id,
                msg_id,
                f"<blockquote>❌ <b>Conversion Failed</b></blockquote>\n<blockquote>{html.escape(err_reason or 'Could not convert this video.')}</blockquote>",
                parse_mode="HTML",
                reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
            )
            return True

        try:
            await edit_message_text(
                chat_id,
                msg_id,
                (
                    f"<blockquote>🎞️ <b>HD GIF Ready</b></blockquote>\n"
                    f"<blockquote><code>✓</code> Uploading to Telegram...\n"
                    f"<code>{_make_bar(100)}</code> <b>100%</b></blockquote>"
                ),
                parse_mode="HTML",
            )
            await asyncio.sleep(0.25)
        except Exception:
            pass

        ext = "gif" if mode == "gif" else "mp4"
        ctype = "image/gif" if mode == "gif" else "video/mp4"
        send_res = await send_file_bytes(
            "sendAnimation",
            "animation",
            chat_id,
            out_bytes,
            f"synva_hd.{ext}",
            ctype,
            caption=f"<blockquote>🎞️ <b>HD GIF Ready</b> • <i>{config.BOT_NAME}</i></blockquote>",
            reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
        )
        if not send_res or not send_res.get("ok"):
            await edit_message_text(
                chat_id,
                msg_id,
                "<blockquote>❌ <b>Upload Failed</b></blockquote>\n<blockquote>Telegram rejected the file. Try HD Animation or a shorter clip.</blockquote>",
                parse_mode="HTML",
                reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
            )
            return True

        try:
            await delete_message(chat_id, msg_id)
        except Exception:
            pass
        return True

    return False


async def handle_message(chat_id: int, msg: dict, user_id: int, text: str) -> bool:
    if user_id not in gif_sessions or not gif_sessions[user_id].get("awaiting_video"):
        return False
    v_obj = msg.get("video") or msg.get("animation")
    if v_obj and v_obj.get("file_id"):
        await start_gif_studio(chat_id, msg["message_id"], user_id, msg)
        return True
    return False