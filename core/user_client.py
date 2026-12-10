import asyncio
import logging
import re
import time
from typing import Optional, Tuple, Union

from core import config

try:
    from pyrogram import Client
    from pyrogram.errors import FloodWait, RPCError
    from pyrogram.raw import functions, types

    _PYROGRAM_AVAILABLE = True
except ImportError:
    Client = None
    FloodWait = Exception
    RPCError = Exception
    functions = None
    types = None
    _PYROGRAM_AVAILABLE = False

logger = logging.getLogger("synva.user_client")

_client = None
_started = False
_authorized = False
_lifecycle_lock = asyncio.Lock()
_flood_wait_until = 0.0

_in_flight: dict[str, asyncio.Task] = {}
_negative_cache: dict[str, float] = {}

_NEGATIVE_TTL_SECONDS = 300.0
_UNSUPPORTED_TTL_SECONDS = 600.0
_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,32}$")
_REG_MONTH_RE = re.compile(r"^(0[1-9]|1[0-2])\.\d{4}$")

_AUTH_ERROR_NAMES = {
    "AUTH_KEY_UNREGISTERED",
    "AUTH_KEY_INVALID",
    "AUTH_KEY_PERM_EMPTY",
    "SESSION_REVOKED",
    "SESSION_EXPIRED",
    "USER_DEACTIVATED",
    "USER_DEACTIVATED_BAN",
}

_UNAVAILABLE_RPC_NAMES = {
    "USERNAME_NOT_OCCUPIED",
    "USERNAME_INVALID",
    "PEER_ID_INVALID",
    "USER_ID_INVALID",
    "CHANNEL_INVALID",
    "CHANNEL_PRIVATE",
    "USER_PRIVACY_RESTRICTED",
}


def is_user_client_ready() -> bool:
    return bool(
        _PYROGRAM_AVAILABLE
        and _started
        and _authorized
        and _client is not None
        and getattr(_client, "is_connected", False)
    )


def _normalize_target(target: Union[int, str, None]) -> Optional[Tuple[str, Union[int, str]]]:
    if target is None or isinstance(target, bool):
        return None
    if isinstance(target, int):
        if target <= 0:
            return None
        return f"id:{target}", target
    if isinstance(target, str):
        raw = target.strip()
        if not raw:
            return None
        if raw.lstrip("-").isdigit():
            uid = int(raw)
            if uid <= 0:
                return None
            return f"id:{uid}", uid
        uname = raw.lstrip("@").strip()
        if not _USERNAME_RE.fullmatch(uname):
            return None
        return f"u:{uname.lower()}", uname
    return None


def _is_valid_registration_month(value) -> bool:
    if not isinstance(value, str):
        return False
    cleaned = value.strip()
    if not cleaned:
        return False
    return bool(_REG_MONTH_RE.fullmatch(cleaned))


def _prune_negative_cache(now: float) -> None:
    if len(_negative_cache) < 2000:
        return
    expired = [k for k, exp in _negative_cache.items() if exp <= now]
    for k in expired:
        _negative_cache.pop(k, None)
    while len(_negative_cache) >= 2000:
        _negative_cache.pop(next(iter(_negative_cache)))


async def _safe_close_client(client) -> None:
    if client is None:
        return
    try:
        if getattr(client, "is_initialized", False):
            await asyncio.wait_for(client.terminate(), timeout=5.0)
    except Exception:
        pass
    try:
        if getattr(client, "is_connected", False):
            await asyncio.wait_for(client.disconnect(), timeout=5.0)
    except Exception:
        pass


async def start_user_client() -> bool:
    global _client, _started, _authorized

    async with _lifecycle_lock:
        if _started and _authorized and _client is not None and getattr(_client, "is_connected", False):
            return True

        if not config.is_user_client_configured():
            _started = False
            _authorized = False
            return False

        if not _PYROGRAM_AVAILABLE:
            logger.warning("Pyrogram/Pyrofork is not installed; User Client registration lookup disabled")
            _started = False
            _authorized = False
            return False

        if _client is not None:
            await _safe_close_client(_client)
            _client = None
            _started = False
            _authorized = False

        client = Client(
            name="synva_user_client",
            api_id=config.API_ID,
            api_hash=config.API_HASH,
            session_string=config.USER_SESSION,
            in_memory=True,
            no_updates=True,
        )

        try:
            is_authorized = await asyncio.wait_for(client.connect(), timeout=15.0)
            if not is_authorized:
                logger.warning("User Client session is not authorized; registration lookup disabled")
                await _safe_close_client(client)
                return False

            await asyncio.wait_for(client.initialize(), timeout=15.0)
            me = await asyncio.wait_for(client.get_me(), timeout=10.0)
            if not me or getattr(me, "is_bot", False):
                logger.warning("USER_SESSION must belong to an authorized user account, not a bot")
                await _safe_close_client(client)
                return False

            _client = client
            _started = True
            _authorized = True
            logger.info("User Client started and authorized (user_id=%s)", getattr(me, "id", "unknown"))
            return True
        except Exception as exc:
            logger.warning("User Client startup failed: %s", config.redact_secret(str(exc)))
            await _safe_close_client(client)
            _client = None
            _started = False
            _authorized = False
            return False


async def stop_user_client() -> None:
    global _client, _started, _authorized

    async with _lifecycle_lock:
        client = _client
        _client = None
        _started = False
        _authorized = False

        for task in list(_in_flight.values()):
            if not task.done():
                task.cancel()
        _in_flight.clear()

        if client is not None:
            await _safe_close_client(client)
            logger.info("User Client stopped cleanly")


def _extract_rpc_error_id(exc: Exception) -> str:
    err_id = getattr(exc, "ID", None)
    if isinstance(err_id, str) and err_id:
        return err_id.upper()
    return type(exc).__name__.upper()


async def _fetch_registration_month(
    cache_key: str,
    resolve_arg: Union[int, str],
    *,
    is_bot: Optional[bool],
    timeout: float,
) -> Optional[str]:
    global _authorized, _flood_wait_until

    client = _client
    if client is None or not is_user_client_ready():
        return None

    try:
        async def _run() -> Optional[str]:
            peer = await client.resolve_peer(resolve_arg)
            if peer is None:
                return None

            user_peer_types = tuple(
                t
                for t in (
                    getattr(types, "InputPeerUser", None),
                    getattr(types, "InputPeerSelf", None),
                    getattr(types, "InputPeerUserFromMessage", None),
                )
                if t is not None
            )
            if not user_peer_types or not isinstance(peer, user_peer_types):
                _prune_negative_cache(time.time())
                _negative_cache[cache_key] = time.time() + _UNSUPPORTED_TTL_SECONDS
                return None

            if is_bot is None and hasattr(functions, "users") and hasattr(functions.users, "GetUsers"):
                users_res = await client.invoke(functions.users.GetUsers(id=[peer]))
                if isinstance(users_res, list) and users_res:
                    target_user = users_res[0]
                    if getattr(target_user, "bot", False):
                        _prune_negative_cache(time.time())
                        _negative_cache[cache_key] = time.time() + _UNSUPPORTED_TTL_SECONDS
                        return None

            peer_settings_res = await client.invoke(functions.messages.GetPeerSettings(peer=peer))
            settings_obj = getattr(peer_settings_res, "settings", None)
            reg_month = getattr(settings_obj, "registration_month", None)
            if _is_valid_registration_month(reg_month):
                return reg_month.strip()

            _prune_negative_cache(time.time())
            _negative_cache[cache_key] = time.time() + _NEGATIVE_TTL_SECONDS
            return None

        return await asyncio.wait_for(_run(), timeout=timeout)
    except FloodWait as exc:
        wait_secs = getattr(exc, "value", 30)
        try:
            wait_secs = max(5, min(int(wait_secs), 3600))
        except Exception:
            wait_secs = 30
        _flood_wait_until = time.time() + wait_secs
        logger.warning("User Client FloodWait for %ss; pausing registration lookups", wait_secs)
        return None
    except asyncio.TimeoutError:
        logger.warning("User Client registration lookup timed out for target")
        return None
    except RPCError as exc:
        err_name = _extract_rpc_error_id(exc)
        if err_name in _AUTH_ERROR_NAMES:
            _authorized = False
            logger.warning("User Client session invalidated (%s); disabling registration lookup", err_name)
        elif err_name in _UNAVAILABLE_RPC_NAMES:
            _prune_negative_cache(time.time())
            _negative_cache[cache_key] = time.time() + _NEGATIVE_TTL_SECONDS
        else:
            logger.debug("User Client RPC error (%s): %s", err_name, config.redact_secret(str(exc)))
        return None
    except asyncio.CancelledError:
        return None
    except Exception as exc:
        logger.warning("User Client registration lookup error: %s", config.redact_secret(str(exc)))
        return None


async def get_registration_month(
    target: Union[int, str, None],
    *,
    is_bot: Optional[bool] = None,
    timeout: float = 8.0,
) -> Optional[str]:
    if is_bot is True:
        return None

    norm = _normalize_target(target)
    if norm is None:
        return None
    cache_key, resolve_arg = norm

    if not is_user_client_ready():
        return None

    now = time.time()
    if now < _flood_wait_until:
        return None

    neg_exp = _negative_cache.get(cache_key)
    if neg_exp is not None:
        if now < neg_exp:
            return None
        _negative_cache.pop(cache_key, None)

    existing_task = _in_flight.get(cache_key)
    if existing_task is not None and not existing_task.done():
        try:
            return await asyncio.wait_for(asyncio.shield(existing_task), timeout=timeout)
        except Exception:
            return None

    task = asyncio.create_task(
        _fetch_registration_month(cache_key, resolve_arg, is_bot=is_bot, timeout=timeout)
    )
    _in_flight[cache_key] = task
    try:
        return await asyncio.wait_for(asyncio.shield(task), timeout=timeout + 0.5)
    except Exception:
        return None
    finally:
        if _in_flight.get(cache_key) is task:
            _in_flight.pop(cache_key, None)
