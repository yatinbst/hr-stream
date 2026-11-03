import hmac
import secrets
import time
import uuid
from datetime import datetime, timezone

from fastapi import HTTPException, Request, Response

from app.config import get_settings
from app.security import derive_playback_secret, hash_api_key

SESSION_COOKIE = "edustream_session"
SESSION_TTL_SECONDS = 30 * 24 * 60 * 60
LOGIN_CODE_TTL_SECONDS = 5 * 60


def _sign_session(user_id: int, expires_at: int, session_id: str) -> str:
    settings = get_settings()
    secret = derive_playback_secret(settings.api_hash, settings.bot_token)
    payload = f"{user_id}:{expires_at}:{session_id}".encode("utf-8")
    import hashlib

    return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def parse_session_cookie(value: str | None) -> tuple[int, int, str] | None:
    if not value:
        return None
    try:
        user_text, expires_text, session_id, signature = value.split(".", 3)
        user_id = int(user_text)
        expires_at = int(expires_text)
    except (ValueError, AttributeError):
        return None
    if user_id <= 0 or expires_at <= int(time.time()):
        return None
    if not hmac.compare_digest(signature, _sign_session(user_id, expires_at, session_id)):
        return None
    return user_id, expires_at, session_id


async def create_login_code(database, telegram_user_id: int) -> tuple[str, datetime]:
    code = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    expires_at = datetime.fromtimestamp(now.timestamp() + LOGIN_CODE_TTL_SECONDS, timezone.utc)
    await database.login_tokens.insert_one({
        "login_id": uuid.uuid4().hex,
        "token_hash": hash_api_key(code),
        "telegram_user_id": telegram_user_id,
        "created_at": now,
        "expires_at": expires_at,
    })
    return code, expires_at


async def exchange_login_code(database, code: str) -> tuple[dict, str, int]:
    record = await database.login_tokens.find_one_and_delete({
        "token_hash": hash_api_key(code),
        "expires_at": {"$gt": datetime.now(timezone.utc)},
    })
    if not record:
        raise HTTPException(status_code=401, detail="Login link is invalid, expired, or already used")
    user_id = int(record["telegram_user_id"])
    user = await database.users.find_one({"telegram_user_id": user_id})
    if not user:
        raise HTTPException(status_code=403, detail="Telegram user is not registered")
    if user.get("banned") or user.get("api_access") is False:
        raise HTTPException(status_code=403, detail="Account access is disabled")

    now = datetime.now(timezone.utc)
    expires_at = int(now.timestamp()) + SESSION_TTL_SECONDS
    session_id = secrets.token_urlsafe(32)
    await database.web_sessions.insert_one({
        "session_hash": hash_api_key(session_id),
        "user_id": user_id,
        "created_at": now,
        "expires_at": datetime.fromtimestamp(expires_at, timezone.utc),
    })
    value = f"{user_id}.{expires_at}.{session_id}.{_sign_session(user_id, expires_at, session_id)}"
    return user, value, expires_at


async def current_user(request: Request) -> dict | None:
    parsed = parse_session_cookie(request.cookies.get(SESSION_COOKIE))
    if not parsed:
        return None
    user_id, _, session_id = parsed
    database = request.app.state.database
    session = await database.web_sessions.find_one({
        "session_hash": hash_api_key(session_id),
        "user_id": user_id,
        "expires_at": {"$gt": datetime.now(timezone.utc)},
    })
    if not session:
        return None
    user = await database.users.find_one({"telegram_user_id": user_id})
    if not user or user.get("banned") or user.get("api_access") is False:
        return None
    return user


def set_session_cookie(response: Response, value: str, expires_at: int, request: Request) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        value,
        max_age=max(0, expires_at - int(time.time())),
        expires=expires_at,
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="lax",
        path="/",
    )


async def clear_session(request: Request, response: Response) -> None:
    parsed = parse_session_cookie(request.cookies.get(SESSION_COOKIE))
    if parsed:
        _, _, session_id = parsed
        await request.app.state.database.web_sessions.delete_one({"session_hash": hash_api_key(session_id)})
    response.delete_cookie(SESSION_COOKIE, path="/", httponly=True, secure=request.url.scheme == "https", samesite="lax")
