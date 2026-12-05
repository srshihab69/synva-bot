import html
import time
from urllib.parse import quote

from aiohttp import web

from core import config
from features.vault.manager import get_lock, get_vault, save_vault
from security.crypto import (
    make_cookie_token,
    make_stream_token,
    verify_cookie_token,
    verify_stream_token,
    verify_vault_password,
)


def _render_status_page(title: str, subtitle: str, status: int = 404, bot_link: str = "") -> web.Response:
    btn_html = (
        f'<a href="{html.escape(bot_link, quote=True)}" class="btn">🤖 Open in Telegram</a>'
        if bot_link
        else ""
    )
    page = f"""<!DOCTYPE html>
<html>
<head>
    <title>{html.escape(title)} - {config.BOT_NAME}</title>
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <style>
        body {{ font-family: 'Segoe UI', Arial, sans-serif; background: radial-gradient(circle at top, #1e293b, #090d16); color: #fff; display: flex; flex-direction: column; align-items: center; justify-content: center; height: 100vh; margin: 0; padding: 15px; box-sizing: border-box; }}
        .container {{ text-align: center; max-width: 500px; width: 100%; background: rgba(30, 41, 59, 0.85); backdrop-filter: blur(12px); padding: 28px; border-radius: 16px; border: 1px solid rgba(255,255,255,0.08); box-shadow: 0 10px 30px rgba(0,0,0,0.5); }}
        p {{ color: #94a3b8; font-size: 15px; line-height: 1.6; }}
        .btn {{ display: inline-block; background: linear-gradient(135deg, #38bdf8, #0284c7); color: #fff; padding: 11px 22px; font-size: 14px; font-weight: bold; text-decoration: none; border-radius: 10px; margin-top: 12px; }}
    </style>
</head>
<body>
    <div class="container">
        <h3>{html.escape(title)}</h3>
        <p>{html.escape(subtitle)}</p>
        {btn_html}
    </div>
</body>
</html>"""
    return web.Response(text=page, status=status, content_type="text/html")


def _render_password_page(filename: str, error_msg: str = "") -> web.Response:
    safe_file = html.escape(filename, quote=True)
    err_html = f'<p class="err">{html.escape(error_msg)}</p>' if error_msg else ""
    page = f"""<!DOCTYPE html>
<html>
<head>
    <title>Locked Media - {config.BOT_NAME}</title>
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <style>
        body {{ font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; background: radial-gradient(circle at top, #1e293b, #090d16); color: #fff; display: flex; flex-direction: column; align-items: center; justify-content: center; min-height: 100vh; margin: 0; padding: 15px; box-sizing: border-box; }}
        .container {{ text-align: center; max-width: 440px; width: 100%; background: rgba(30, 41, 59, 0.85); backdrop-filter: blur(12px); padding: 28px; border-radius: 18px; border: 1px solid rgba(255,255,255,0.08); box-shadow: 0 12px 35px rgba(0,0,0,0.6); }}
        p {{ color: #94a3b8; font-size: 14px; }}
        .err {{ color: #f87171; font-weight: 600; margin-top: 8px; }}
        input {{ width: 100%; box-sizing: border-box; padding: 12px 14px; border-radius: 10px; border: 1px solid rgba(255,255,255,0.15); background: #0f172a; color: #fff; font-size: 15px; margin-top: 14px; outline: none; }}
        button {{ width: 100%; margin-top: 14px; background: linear-gradient(135deg, #22c55e, #16a34a); color: #fff; border: none; padding: 12px; font-size: 15px; font-weight: bold; border-radius: 10px; cursor: pointer; }}
    </style>
</head>
<body>
    <div class="container">
        <h3>🔒 Password Protected Media</h3>
        <p>Enter the password to unlock and view this file.</p>
        {err_html}
        <form method="POST" action="/sr/{safe_file}">
            <input type="password" name="password" placeholder="Enter password..." required autofocus />
            <button type="submit">🔓 Unlock Media</button>
        </form>
    </div>
</body>
</html>"""
    return web.Response(text=page, status=200, content_type="text/html")


def _render_media_response(filename: str, media_data: dict, rule: dict, set_unlock: bool = False, set_seen: bool = False) -> web.Response:
    vid = rule["vault_id"]
    vt = quote(make_stream_token(filename, vid, ttl=900), safe="")
    file_type = media_data.get("fileType", "file")
    safe_file = html.escape(filename, quote=True)
    stream_url = f"/dl/{safe_file}?vt={vt}"
    download_url = f"/dl/{safe_file}?download=1&vt={vt}"
    file_size = html.escape(media_data.get("size", "N/A"))

    if file_type in ("photo", "sticker", "gif"):
        media_html = f'<img src="{stream_url}" alt="Media Viewer" style="max-width: 100%; max-height: 60vh; border-radius: 10px; object-fit: contain;" />'
    elif file_type == "video":
        media_html = f'<video src="{stream_url}" controls autoplay playsinline style="max-width: 100%; max-height: 60vh; border-radius: 10px; outline: none;"></video>'
    elif file_type in ("audio", "voice"):
        media_html = f'<audio src="{stream_url}" controls autoplay style="width: 100%; margin: 20px 0;"></audio>'
    else:
        media_html = '<p style="color: #94a3b8;">Document or file ready for download.</p>'

    viewer_html = f"""<!DOCTYPE html>
<html>
<head>
    <title>View Media - {config.BOT_NAME}</title>
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <style>
        body {{ font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; background: radial-gradient(circle at top, #1e293b, #090d16); color: #fff; display: flex; flex-direction: column; align-items: center; justify-content: center; min-height: 100vh; margin: 0; padding: 15px; box-sizing: border-box; }}
        .container {{ text-align: center; max-width: 560px; width: 100%; background: rgba(30, 41, 59, 0.85); backdrop-filter: blur(12px); padding: 24px; border-radius: 18px; border: 1px solid rgba(255,255,255,0.08); box-shadow: 0 12px 35px rgba(0,0,0,0.6); }}
        .badge {{ display: inline-block; background: rgba(56, 189, 248, 0.15); color: #38bdf8; border: 1px solid rgba(56, 189, 248, 0.35); padding: 4px 12px; border-radius: 999px; font-size: 12px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.6px; margin-bottom: 10px; }}
        .media-box {{ margin: 15px 0; display: flex; justify-content: center; align-items: center; background: #090d16; border-radius: 12px; padding: 12px; min-height: 200px; border: 1px solid rgba(255,255,255,0.05); }}
        .download-btn {{ display: inline-block; background: linear-gradient(135deg, #38bdf8, #0284c7); color: #fff; padding: 12px 26px; font-size: 15px; font-weight: bold; text-decoration: none; border-radius: 10px; margin-top: 12px; transition: transform 0.15s, opacity 0.15s; box-shadow: 0 4px 15px rgba(56, 189, 248, 0.35); }}
        .download-btn:hover {{ transform: translateY(-1px); opacity: 0.95; }}
        .footer {{ margin-top: 16px; font-size: 12px; color: #64748b; }}
    </style>
</head>
<body>
    <div class="container">
        <div class="badge">{html.escape(file_type)} • {file_size}</div>
        <h3 style="margin: 4px 0 8px 0; color: #f8fafc;">✨ Media Viewer</h3>
        <div class="media-box">
            {media_html}
        </div>
        <a href="{download_url}" class="download-btn" download>📥 Download File</a>
        <div class="footer">Powered by {config.BOT_NAME}</div>
    </div>
</body>
</html>"""
    resp = web.Response(text=viewer_html, status=200, content_type="text/html")
    if set_unlock:
        resp.set_cookie(f"nm_unlock_{vid}", make_cookie_token("unlock", vid, 900), httponly=True, samesite="Lax", max_age=900)
    if set_seen:
        resp.set_cookie(f"nm_seen_{vid}", make_cookie_token("seen", vid, 86400), httponly=True, samesite="Lax", max_age=86400)
    return resp


async def render_web_viewer(request: web.Request, filename: str, media_data: dict) -> web.Response:
    if not media_data or not media_data.get("fileId"):
        return _render_status_page("❌ Link Expired or Not Found", f"This media link has expired or is invalid. Send the file to {config.BOT_NAME} again.", 404)

    vid = media_data.get("vaultId") or filename
    rule = await get_vault(vid, media_data)
    if not rule or rule["revoked"]:
        return _render_status_page("🗑️ Link Removed", "This link was removed by its creator.", 410)

    if rule["expires_at"] > 0 and time.time() > rule["expires_at"]:
        return _render_status_page("⌛ Link Expired", "This media link has passed its expiration time.", 410)

    if rule["access_mode"] in ("only_me", "specific"):
        bot_u = config.bot_state.get("username") or ""
        s_key = rule.get("share_key") or vid
        bot_link = f"https://t.me/{bot_u}?start={s_key}" if bot_u and s_key else ""
        return _render_status_page("🔒 Private Telegram Link", "This link is restricted to specific Telegram user(s) and cannot be opened in a browser.", 403, bot_link=bot_link)

    if rule["password_hash"]:
        unlock_cookie = request.cookies.get(f"nm_unlock_{vid}", "")
        if not verify_cookie_token(unlock_cookie, "unlock", vid):
            if rule["max_views"] > 0 and rule["view_count"] >= rule["max_views"]:
                return _render_status_page("🚫 View Limit Reached", f"This link has reached its maximum of {rule['max_views']} view(s).", 410)
            return _render_password_page(filename)

    lock = get_lock(vid)
    set_seen = False
    async with lock:
        fresh = await get_vault(vid, media_data)
        if fresh["max_views"] > 0:
            seen_cookie = request.cookies.get(f"nm_seen_{vid}", "")
            already_seen = fresh["max_views"] > 1 and verify_cookie_token(seen_cookie, "seen", vid)
            if not already_seen:
                if fresh["view_count"] >= fresh["max_views"]:
                    return _render_status_page("🚫 View Limit Reached", f"This link has reached its maximum of {fresh['max_views']} view(s).", 410)
                fresh["view_count"] += 1
                await save_vault(fresh)
                set_seen = fresh["max_views"] > 1
        else:
            fresh["view_count"] += 1
            await save_vault(fresh)

    return _render_media_response(filename, media_data, fresh, set_seen=set_seen)


async def handle_web_unlock(request: web.Request, filename: str, media_data: dict) -> web.Response:
    if not media_data or not media_data.get("fileId"):
        return _render_status_page("❌ Link Expired or Not Found", "This media link has expired or is invalid.", 404)

    vid = media_data.get("vaultId") or filename
    rule = await get_vault(vid, media_data)
    if not rule or rule["revoked"]:
        return _render_status_page("🗑️ Link Removed", "This link was removed by its creator.", 410)

    if rule["expires_at"] > 0 and time.time() > rule["expires_at"]:
        return _render_status_page("⌛ Link Expired", "This media link has passed its expiration time.", 410)

    if rule["access_mode"] in ("only_me", "specific"):
        return _render_status_page("🔒 Private Telegram Link", "This link cannot be opened in a browser.", 403)

    post_data = await request.post()
    submitted_pw = (post_data.get("password") or "").strip()
    if rule["password_hash"] and not verify_vault_password(vid, submitted_pw, rule["password_hash"]):
        return _render_password_page(filename, "❌ Incorrect password. Please try again.")

    lock = get_lock(vid)
    set_seen = False
    async with lock:
        fresh = await get_vault(vid, media_data)
        if fresh["max_views"] > 0:
            seen_cookie = request.cookies.get(f"nm_seen_{vid}", "")
            already_seen = fresh["max_views"] > 1 and verify_cookie_token(seen_cookie, "seen", vid)
            if not already_seen:
                if fresh["view_count"] >= fresh["max_views"]:
                    return _render_status_page("🚫 View Limit Reached", f"This link has reached its maximum of {fresh['max_views']} view(s).", 410)
                fresh["view_count"] += 1
                await save_vault(fresh)
                set_seen = fresh["max_views"] > 1
        else:
            fresh["view_count"] += 1
            await save_vault(fresh)

    return _render_media_response(filename, media_data, fresh, set_unlock=True, set_seen=set_seen)


async def is_web_stream_authorized(request: web.Request, filename: str, media_data: dict) -> bool:
    if not media_data or not media_data.get("fileId"):
        return False
    vid = media_data.get("vaultId") or filename
    rule = await get_vault(vid, media_data)
    if not rule or rule["revoked"]:
        return False
    if rule["expires_at"] > 0 and time.time() > rule["expires_at"]:
        return False
    if rule["access_mode"] in ("only_me", "specific"):
        return False
    vt = request.query.get("vt", "")
    if verify_stream_token(vt, filename, vid):
        return True
    return False