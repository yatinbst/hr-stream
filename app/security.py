import hashlib
import hmac
import secrets
import time
from urllib.parse import quote


def derive_admin_token(bot_token: str, admin_id: int) -> str:
    payload = f"hr-stream-admin:{admin_id}".encode("utf-8")
    return hmac.new(bot_token.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def derive_playback_secret(api_hash: str, bot_token: str) -> str:
    payload = f"hr-stream-playback:{bot_token}".encode("utf-8")
    return hmac.new(api_hash.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def derive_webhook_secret(bot_token: str) -> str:
    return hmac.new(bot_token.encode("utf-8"), b"hr-stream-webhook-v1", hashlib.sha256).hexdigest()


def generate_api_key() -> str:
    return "hrs_" + secrets.token_urlsafe(36)


def hash_api_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def sign_playback(file_id: str, key_id: str, expires_at: int, secret: str) -> str:
    payload = f"{file_id}:{key_id}:{expires_at}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def create_owner_playback_url(file_id: str, owner_id: int, base_url: str, expires_at: int, secret: str) -> str:
    owner_key = f"owner:{owner_id}"
    signature = sign_playback(file_id, owner_key, expires_at, secret)
    return (
        f"{base_url.rstrip('/')}/api/v1/stream/{quote(file_id)}"
        f"?owner={owner_id}&expires={expires_at}&sig={signature}"
    )


def create_owner_permanent_url(
    file_id: str,
    owner_id: int,
    base_url: str,
    secret: str,
    path: str,
    extra_query: str = "",
) -> str:
    owner_key = f"owner:{owner_id}"
    signature = sign_playback(file_id, owner_key, 0, secret)
    query = f"owner={owner_id}&expires=0&permanent=1&sig={signature}"
    if extra_query:
        query += "&" + extra_query.lstrip("&")
    return f"{base_url.rstrip('/')}/{path.lstrip('/')}?{query}"


def verify_playback(file_id: str, key_id: str, expires_at: int, signature: str, secret: str) -> bool:
    if expires_at and expires_at <= int(time.time()):
        return False
    expected = sign_playback(file_id, key_id, expires_at, secret)
    return hmac.compare_digest(expected, signature)
