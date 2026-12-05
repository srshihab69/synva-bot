import time
from collections import deque

from core import config
from core.telegram_api import check_user_verification, send_message, send_verification_message

_rate_history = {}
_cooldown_until = {}
_last_notice_at = {}

RATE_WINDOW_SEC = 5.0
RATE_MAX_HITS = 8
COOLDOWN_SEC = 6.0


def is_admin(user_id: int) -> bool:
    if not user_id or not config.ADMIN_IDS:
        return False
    try:
        return int(user_id) in config.ADMIN_IDS
    except Exception:
        return False


def check_rate_limit(user_id: int) -> tuple:
    if not user_id:
        return True, 0.0
    if is_admin(user_id):
        return True, 0.0

    now = time.monotonic()
    until = _cooldown_until.get(user_id, 0.0)
    if until > now:
        return False, round(until - now, 1)

    if len(_rate_history) > 10000:
        _rate_history.clear()
        _cooldown_until.clear()
        _last_notice_at.clear()

    hist = _rate_history.get(user_id)
    if hist is None:
        hist = deque()
        _rate_history[user_id] = hist

    while hist and now - hist[0] > RATE_WINDOW_SEC:
        hist.popleft()

    hist.append(now)
    if len(hist) > RATE_MAX_HITS:
        _cooldown_until[user_id] = now + COOLDOWN_SEC
        hist.clear()
        return False, COOLDOWN_SEC

    return True, 0.0


def should_send_cooldown_notice(user_id: int) -> bool:
    now = time.monotonic()
    last = _last_notice_at.get(user_id, 0.0)
    if now - last >= COOLDOWN_SEC:
        _last_notice_at[user_id] = now
        return True
    return False


async def verify_membership(user_id: int) -> bool:
    return await check_user_verification(user_id)


async def require_verification(chat_id: int, user_id: int, reply_to_message_id: int = None) -> bool:
    if await verify_membership(user_id):
        return True
    await send_verification_message(chat_id, reply_to_message_id=reply_to_message_id)
    return False


async def require_admin(chat_id: int, user_id: int, reply_to_message_id: int = None) -> bool:
    if config.ADMIN_IDS and is_admin(user_id):
        return True
    if not config.ADMIN_IDS:
        return True
    await send_message(
        chat_id,
        "<blockquote>🔒 <b>Admin Only Command</b></blockquote>",
        parse_mode="HTML",
        reply_markup={"inline_keyboard": [[config.CLOSE_BUTTON]]},
        reply_to_message_id=reply_to_message_id,
    )
    return False


def is_vault_owner(rule: dict, user_id: int) -> bool:
    if not rule or not user_id:
        return False
    try:
        if rule.get("owner_id") and int(rule["owner_id"]) == int(user_id):
            return True
    except Exception:
        pass
    return is_admin(user_id)