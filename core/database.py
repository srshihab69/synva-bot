import asyncio
import json
import logging
import re
import time
from urllib.parse import quote

from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2 import service_account

from core import config
from core.telegram_api import get_session, send_message

logger = logging.getLogger("synva")

_sa_token_cache = {
    "credentials": None,
    "token": "",
    "expires_at": 0.0,
}

_REG_MONTH_RE = re.compile(r"^(0[1-9]|1[0-2])\.\d{4}$")


def fb_key(raw: str) -> str:
    return re.sub(r"[.$#\[\]/]", "_", str(raw))


def is_db_enabled() -> bool:
    return bool(config.FIREBASE_DB_URL)


def is_valid_registration_month(value) -> bool:
    if not isinstance(value, str):
        return False
    cleaned = value.strip()
    if not cleaned or cleaned.startswith("~") or cleaned.lower() in ("unavailable", "n/a", "none"):
        return False
    return bool(_REG_MONTH_RE.fullmatch(cleaned))


def _get_service_account_token() -> str:
    if not config.FIREBASE_SERVICE_ACCOUNT_JSON:
        return ""
    now = time.time()
    if _sa_token_cache["token"] and now < _sa_token_cache["expires_at"] - 120:
        return _sa_token_cache["token"]
    try:
        if _sa_token_cache["credentials"] is None:
            info = json.loads(config.FIREBASE_SERVICE_ACCOUNT_JSON)
            _sa_token_cache["credentials"] = service_account.Credentials.from_service_account_info(
                info,
                scopes=[
                    "https://www.googleapis.com/auth/userinfo.email",
                    "https://www.googleapis.com/auth/firebase.database",
                ],
            )
        creds = _sa_token_cache["credentials"]
        if not creds.valid:
            creds.refresh(GoogleAuthRequest())
        _sa_token_cache["token"] = creds.token or ""
        _sa_token_cache["expires_at"] = now + 3000
        return _sa_token_cache["token"]
    except Exception as exc:
        logger.warning("Service account auth error: %s", config.redact_secret(str(exc)))
        return ""


async def fb_url(path: str) -> str:
    base = f"{config.FIREBASE_DB_URL}/{path.lstrip('/')}.json"
    if config.FIREBASE_SERVICE_ACCOUNT_JSON:
        token = await asyncio.to_thread(_get_service_account_token)
        if token:
            return f"{base}?access_token={quote(token, safe='')}"
    if config.FIREBASE_DB_SECRET:
        return f"{base}?auth={quote(config.FIREBASE_DB_SECRET, safe='')}"
    return base


async def fb_request(method: str, path: str, data=None):
    session = get_session()
    if not is_db_enabled() or session is None:
        return None
    try:
        url = await fb_url(path)
        async with session.request(method, url, json=data) as resp:
            if resp.status in (200, 201, 204):
                if resp.content_length == 0:
                    return None
                return await resp.json()
            logger.warning("Firebase %s %s status %s", method, path, resp.status)
    except Exception as exc:
        logger.warning("Firebase %s error: %s", method, config.redact_secret(str(exc)))
    return None


async def test_db_connection() -> tuple:
    t0 = time.perf_counter()
    if not is_db_enabled():
        return False, 0, "Not Configured"
    session = get_session()
    if session is None:
        return False, 0, "Session Closed"
    try:
        url = await fb_url("stats/health")
        async with session.put(url, json={"ping": int(time.time())}) as resp:
            ms = round((time.perf_counter() - t0) * 1000)
            if resp.status in (200, 201, 204):
                return True, ms, "Connected"
            return False, ms, f"HTTP {resp.status}"
    except Exception as exc:
        ms = round((time.perf_counter() - t0) * 1000)
        return False, ms, config.redact_secret(str(exc))[:35]


def _merge_profile(existing: dict, incoming: dict) -> dict:
    merged = dict(existing or {})
    for k, v in (incoming or {}).items():
        if v is not None and v != "":
            merged[k] = v
    return merged


def cache_user_memory(user_obj: dict, is_registered: bool = False) -> dict:
    if not user_obj:
        return {}
    uid = user_obj.get("id") or user_obj.get("user_id")
    if uid:
        try:
            uid_int = int(uid)
        except Exception:
            return {}
        if is_registered:
            config.active_users.add(uid_int)
        existing = config.user_id_cache.get(uid_int, {})
        merged = _merge_profile(existing, user_obj)
        merged["id"] = uid_int
        if len(config.user_id_cache) >= 10000 and uid_int not in config.user_id_cache:
            config.user_id_cache.pop(next(iter(config.user_id_cache)))
        config.user_id_cache[uid_int] = merged
        uname = merged.get("username")
        if uname:
            key = f"@{uname.lower()}"
            if len(config.username_cache) >= 10000 and key not in config.username_cache:
                config.username_cache.pop(next(iter(config.username_cache)))
            config.username_cache[key] = merged
        return merged
    if user_obj.get("username"):
        key = f"@{user_obj['username'].lower()}"
        existing = config.username_cache.get(key, {})
        merged = _merge_profile(existing, user_obj)
        config.username_cache[key] = merged
        return merged
    return {}


async def save_registered_user(user_obj: dict):
    if not user_obj or user_obj.get("is_bot"):
        return
    uid = user_obj.get("id") or user_obj.get("user_id")
    if not uid:
        return
    try:
        uid_int = int(uid)
    except Exception:
        return

    was_registered = uid_int in config.active_users
    prev = dict(config.user_id_cache.get(uid_int, {}))
    merged = cache_user_memory(user_obj, is_registered=True)

    changed = not was_registered or any(
        prev.get(k) != merged.get(k)
        for k in ("first_name", "last_name", "username", "language_code", "is_premium")
    )
    if not changed or not is_db_enabled():
        return

    now_ts = int(time.time())
    payload = {
        "id": uid_int,
        "first_name": merged.get("first_name", ""),
        "last_name": merged.get("last_name", ""),
        "username": merged.get("username", ""),
        "language_code": merged.get("language_code", ""),
        "is_premium": merged.get("is_premium"),
        "type": "private",
        "updated_at": now_ts,
    }
    if not prev.get("joined_at"):
        payload["joined_at"] = now_ts
        merged["joined_at"] = now_ts
    clean_payload = {k: v for k, v in payload.items() if v is not None and v != ""}
    await fb_request("PATCH", f"bot_users/{fb_key(uid_int)}", clean_payload)
    if merged.get("username"):
        uname_clean = fb_key(merged["username"].lower())
        await fb_request("PUT", f"usernames/{uname_clean}", uid_int)


async def save_user(user_obj: dict, log_to_group_text: str = ""):
    if not user_obj:
        return
    uid = user_obj.get("id") or user_obj.get("user_id")
    existing_db = {}
    if uid and int(uid) not in config.user_id_cache and is_db_enabled():
        fetched = await fb_request("GET", f"saved_profiles/{fb_key(uid)}")
        if isinstance(fetched, dict):
            existing_db = fetched
            cache_user_memory(existing_db, is_registered=False)

    merged = cache_user_memory({**existing_db, **user_obj}, is_registered=False)
    if uid and is_db_enabled():
        payload = {
            "id": int(uid),
            "first_name": merged.get("first_name", ""),
            "last_name": merged.get("last_name", ""),
            "username": merged.get("username", ""),
            "language_code": merged.get("language_code", ""),
            "is_premium": merged.get("is_premium"),
            "is_bot": merged.get("is_bot"),
            "bio": merged.get("bio", "") or merged.get("description", ""),
            "photo_id": merged.get("photo_id", ""),
            "est_reg": merged.get("est_reg", ""),
            "type": merged.get("type", "private"),
            "updated_at": int(time.time()),
        }
        clean_payload = {k: v for k, v in payload.items() if v is not None and v != ""}
        await fb_request("PATCH", f"saved_profiles/{fb_key(uid)}", clean_payload)
        if merged.get("username"):
            uname_clean = fb_key(merged["username"].lower())
            await fb_request("PUT", f"usernames/{uname_clean}", int(uid))

    if log_to_group_text and config.LOG_GROUP_ID:
        try:
            group_id = int(config.LOG_GROUP_ID) if config.LOG_GROUP_ID.lstrip("-").isdigit() else config.LOG_GROUP_ID
            await send_message(group_id, log_to_group_text, parse_mode="HTML")
        except Exception:
            pass


async def lookup_user_by_id(uid: int) -> dict:
    if uid in config.user_id_cache:
        return config.user_id_cache[uid]
    if not is_db_enabled():
        return None
    data = await fb_request("GET", f"bot_users/{fb_key(uid)}")
    if isinstance(data, dict):
        return cache_user_memory(data, is_registered=True)
    data = await fb_request("GET", f"saved_profiles/{fb_key(uid)}")
    if isinstance(data, dict):
        return cache_user_memory(data, is_registered=False)
    return None


async def lookup_user_by_username(target: str) -> dict:
    key = target.lower() if target.startswith("@") else f"@{target.lower()}"
    if key in config.username_cache:
        return config.username_cache[key]
    if not is_db_enabled():
        return None
    uname_clean = fb_key(key.lstrip("@"))
    uid = await fb_request("GET", f"usernames/{uname_clean}")
    if uid:
        return await lookup_user_by_id(int(uid))
    return None


def _cache_registration_month_memory(uid_int: int | None, username: str | None, reg_month: str) -> None:
    if not is_valid_registration_month(reg_month):
        return
    clean_reg = reg_month.strip()
    if uid_int and uid_int > 0:
        config.registration_month_cache[f"id:{uid_int}"] = clean_reg
    if isinstance(username, str) and username.strip():
        uname_clean = username.lstrip("@").strip().lower()
        if uname_clean:
            config.registration_month_cache[f"u:{uname_clean}"] = clean_reg


async def get_registration_month(user_id=None, username: str | None = None) -> str | None:
    uid_int = None
    if user_id is not None:
        try:
            parsed = int(user_id)
            if parsed > 0:
                uid_int = parsed
        except Exception:
            uid_int = None

    uname_clean = None
    if isinstance(username, str) and username.strip():
        uname_clean = username.lstrip("@").strip().lower() or None

    if uid_int:
        cached = config.registration_month_cache.get(f"id:{uid_int}")
        if is_valid_registration_month(cached):
            return cached.strip()

    if uname_clean:
        cached = config.registration_month_cache.get(f"u:{uname_clean}")
        if is_valid_registration_month(cached):
            return cached.strip()

    if not is_db_enabled():
        return None

    if uid_int is None and uname_clean:
        resolved_uid = await fb_request("GET", f"usernames/{fb_key(uname_clean)}")
        if resolved_uid:
            try:
                parsed = int(resolved_uid)
                if parsed > 0:
                    uid_int = parsed
            except Exception:
                uid_int = None

    if uid_int is None:
        return None

    data = await fb_request("GET", f"registration_months/{fb_key(uid_int)}")
    if isinstance(data, dict):
        reg = data.get("registration_month")
        if is_valid_registration_month(reg):
            clean_reg = reg.strip()
            _cache_registration_month_memory(uid_int, data.get("username") or uname_clean, clean_reg)
            return clean_reg

    return None


async def save_registration_month(user_id=None, registration_month: str | None = None, username: str | None = None) -> bool:
    if not is_valid_registration_month(registration_month):
        return False

    clean_reg = registration_month.strip()
    uid_int = None
    if user_id is not None:
        try:
            parsed = int(user_id)
            if parsed > 0:
                uid_int = parsed
        except Exception:
            uid_int = None

    uname_clean = None
    if isinstance(username, str) and username.strip():
        uname_clean = username.lstrip("@").strip().lower() or None

    if uid_int is None and uname_clean:
        prof = await lookup_user_by_username(uname_clean)
        if prof and (prof.get("id") or prof.get("user_id")):
            try:
                parsed = int(prof.get("id") or prof.get("user_id"))
                if parsed > 0:
                    uid_int = parsed
            except Exception:
                uid_int = None

    existing_mem = None
    if uid_int:
        existing_mem = config.registration_month_cache.get(f"id:{uid_int}")
    elif uname_clean:
        existing_mem = config.registration_month_cache.get(f"u:{uname_clean}")

    _cache_registration_month_memory(uid_int, uname_clean, clean_reg)

    if uid_int is None or not is_db_enabled():
        return True

    if is_valid_registration_month(existing_mem) and existing_mem.strip() == clean_reg:
        return True

    payload = {
        "id": uid_int,
        "registration_month": clean_reg,
        "updated_at": int(time.time()),
    }
    if uname_clean:
        payload["username"] = uname_clean

    await fb_request("PUT", f"registration_months/{fb_key(uid_int)}", payload)
    return True


async def save_media(key: str, media_obj: dict):
    config.media_store[key] = media_obj
    if is_db_enabled():
        user = media_obj.get("user") or {}
        compact_user = {
            "id": user.get("id"),
            "first_name": user.get("first_name", ""),
            "username": user.get("username", ""),
        }
        db_obj = {
            "type": media_obj.get("type", "media"),
            "filePath": media_obj.get("filePath", ""),
            "fileId": media_obj.get("fileId", ""),
            "fileType": media_obj.get("fileType", "file"),
            "size": media_obj.get("size", "N/A"),
            "user": compact_user,
            "vaultId": media_obj.get("vaultId", ""),
            "browserKey": media_obj.get("browserKey", ""),
            "shareKey": media_obj.get("shareKey", ""),
            "created_at": int(time.time()),
        }
        await fb_request("PUT", f"media/{fb_key(key)}", db_obj)


async def get_media(key: str) -> dict:
    item = config.media_store.get(key)
    if item:
        return item
    if not is_db_enabled():
        return None
    data = await fb_request("GET", f"media/{fb_key(key)}")
    if isinstance(data, dict) and data.get("fileId"):
        config.media_store[key] = data
        return data
    return None


async def sync_stats():
    if not is_db_enabled():
        return
    await fb_request(
        "PATCH",
        "stats/counters",
        {
            "requests": config.bot_stats["requests"],
            "tiktok_downloads": config.bot_stats["tiktok_downloads"],
            "media_generated": config.bot_stats["media_generated"],
            "yt_searches": config.bot_stats["yt_searches"],
            "updated_at": int(time.time()),
        },
    )


async def load_initial_state():
    if not is_db_enabled():
        logger.info("FIREBASE_DB_URL not set; running with in-memory storage")
        return

    bot_users_data, saved_data, stats_data, reg_months_data = await asyncio.gather(
        fb_request("GET", "bot_users"),
        fb_request("GET", "saved_profiles"),
        fb_request("GET", "stats/counters"),
        fb_request("GET", "registration_months"),
    )

    if isinstance(saved_data, dict):
        for _, p_obj in saved_data.items():
            if isinstance(p_obj, dict):
                cache_user_memory(p_obj, is_registered=False)

    if isinstance(bot_users_data, dict):
        for _, u_obj in bot_users_data.items():
            if isinstance(u_obj, dict):
                cache_user_memory(u_obj, is_registered=True)

    if isinstance(reg_months_data, dict):
        for _, r_obj in reg_months_data.items():
            if isinstance(r_obj, dict):
                reg_val = r_obj.get("registration_month")
                if is_valid_registration_month(reg_val):
                    try:
                        uid_val = int(r_obj.get("id")) if r_obj.get("id") else None
                    except Exception:
                        uid_val = None
                    _cache_registration_month_memory(uid_val, r_obj.get("username"), reg_val)

    logger.info(
        "Loaded %d registered users and %d total cached profiles",
        len(config.active_users),
        len(config.user_id_cache),
    )

    if isinstance(stats_data, dict):
        config.bot_stats["requests"] = max(config.bot_stats["requests"], int(stats_data.get("requests", 0)))
        config.bot_stats["tiktok_downloads"] = max(
            config.bot_stats["tiktok_downloads"], int(stats_data.get("tiktok_downloads", 0))
        )
        config.bot_stats["media_generated"] = max(
            config.bot_stats["media_generated"], int(stats_data.get("media_generated", 0))
        )
        config.bot_stats["yt_searches"] = max(
            config.bot_stats["yt_searches"], int(stats_data.get("yt_searches", 0))
        )
