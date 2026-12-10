import asyncio
import logging
import platform
import time

from aiohttp import web

from core import config, database, user_client
from core.telegram_api import close_session, format_uptime, init_session, tg_api
from features.ai import chat as ai_chat
from features.media.downloader import proxy_telegram_file
from features.vault import web_views
from router.dispatcher import process_update
from security.crypto import verify_webhook_secret
from security.sanitizer import redact_secret

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("synva")

_polling_task = None
_stats_task = None


async def web_index(request: web.Request) -> web.Response:
    return web.json_response(
        {
            "status": "online",
            "bot": config.BOT_NAME,
            "username": f"@{config.bot_state['username']}" if config.bot_state["username"] else "unknown",
            "uptime": format_uptime(time.time() - config.bot_stats["start_time"]),
            "python": platform.python_version(),
        }
    )


async def web_media_viewer(request: web.Request) -> web.Response:
    filename = request.match_info.get("filename", "")
    media_data = await database.get_media(filename)
    return await web_views.render_web_viewer(request, filename, media_data)


async def web_media_unlock(request: web.Request) -> web.Response:
    filename = request.match_info.get("filename", "")
    media_data = await database.get_media(filename)
    return await web_views.handle_web_unlock(request, filename, media_data)


async def web_media_proxy(request: web.Request) -> web.StreamResponse:
    filename = request.match_info.get("filename", "")
    media_data = await database.get_media(filename)
    if not await web_views.is_web_stream_authorized(request, filename, media_data):
        return web.Response(text="Unauthorized or Expired", status=403)
    return await proxy_telegram_file(request, filename, media_data)


async def web_webhook(request: web.Request) -> web.Response:
    req_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not verify_webhook_secret(req_secret):
        return web.Response(text="Forbidden", status=403)

    try:
        update = await request.json()
        host_url = (
            config.RENDER_EXTERNAL_URL
            or config.APP_URL
            or f"{request.scheme}://{request.host}"
        ).rstrip("/")
        asyncio.create_task(process_update(update, host_url))
    except Exception as exc:
        logger.warning("Webhook parse error: %s", redact_secret(str(exc)))
    return web.Response(text="OK", status=200)


async def polling_loop():
    offset = 0
    host_url = (
        config.RENDER_EXTERNAL_URL
        or config.APP_URL
        or f"http://localhost:{config.PORT}"
    ).rstrip("/")
    while True:
        try:
            res = await tg_api("getUpdates", {"offset": offset, "timeout": 25})
            if res and res.get("ok"):
                for update in res.get("result", []):
                    offset = update["update_id"] + 1
                    asyncio.create_task(process_update(update, host_url))
            else:
                await asyncio.sleep(2)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.warning("Polling error: %s", redact_secret(str(exc)))
            await asyncio.sleep(3)


async def periodic_stats_sync():
    while True:
        try:
            await asyncio.sleep(60)
            await database.sync_stats()
        except asyncio.CancelledError:
            break
        except Exception:
            continue


async def on_startup(app: web.Application):
    global _polling_task, _stats_task
    await init_session()
    await database.load_initial_state()
    _stats_task = asyncio.create_task(periodic_stats_sync())

    if config.is_user_client_configured():
        try:
            started = await user_client.start_user_client()
            if not started:
                logger.warning("User Client unavailable; continuing with Bot Client only")
        except Exception as exc:
            logger.warning("User Client startup failed: %s", redact_secret(str(exc)))
    else:
        logger.info("User Client credentials not configured; registration lookup disabled")

    if not config.BOT_TOKEN:
        logger.error("BOT_TOKEN environment variable is missing")
        return

    ai_chat.start_proactive_loop()

    me = await tg_api("getMe")
    if me and me.get("ok") and me["result"].get("username"):
        config.bot_state["username"] = me["result"]["username"]
        logger.info("%s loaded: @%s", config.BOT_NAME, config.bot_state["username"])

    cmd_res = await tg_api("setMyCommands", {"commands": config.BOT_COMMANDS})
    if cmd_res and cmd_res.get("ok"):
        await tg_api("setChatMenuButton", {"menu_button": {"type": "commands"}})
        logger.info("Bot commands menu registered (%d commands)", len(config.BOT_COMMANDS))

    if config.USE_POLLING:
        await tg_api("deleteWebhook", {"drop_pending_updates": False})
        _polling_task = asyncio.create_task(polling_loop())
        logger.info("Running in polling mode")
    else:
        base_url = (config.RENDER_EXTERNAL_URL or config.APP_URL).rstrip("/")
        if base_url:
            hook_payload = {
                "url": f"{base_url}/api/webhook",
                "drop_pending_updates": False,
            }
            if config.WEBHOOK_SECRET:
                hook_payload["secret_token"] = config.WEBHOOK_SECRET
            hook_res = await tg_api("setWebhook", hook_payload)
            if hook_res and hook_res.get("ok"):
                logger.info("Webhook registered at %s/api/webhook", base_url)
            else:
                logger.warning("Webhook registration failed")


async def on_cleanup(app: web.Application):
    await ai_chat.stop_proactive_loop()
    if _polling_task:
        _polling_task.cancel()
        try:
            await _polling_task
        except asyncio.CancelledError:
            pass
    if _stats_task:
        _stats_task.cancel()
        try:
            await _stats_task
        except asyncio.CancelledError:
            pass
    try:
        await user_client.stop_user_client()
    except Exception as exc:
        logger.warning("User Client shutdown error: %s", redact_secret(str(exc)))
    await database.sync_stats()
    await close_session()


def create_app() -> web.Application:
    app = web.Application()
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    app.router.add_get("/", web_index)
    app.router.add_get("/sr/{filename}", web_media_viewer)
    app.router.add_post("/sr/{filename}", web_media_unlock)
    app.router.add_get("/dl/{filename}", web_media_proxy)
    app.router.add_post("/api/webhook", web_webhook)
    return app
