import hashlib
import hmac
import secrets
import time


def derive_admin_token(bot_token: str, admin_id: int) -> str:
    payload = f"hr-stream-admin:{admin_id}".encode("utf-8")
    return hmac.new(bot_token.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def derive_playback_secret(api_hash: str, bot_token: str) -> str:
    payload = f"hr-stream-playback:{bot_token}".encode("utf-8")
    return hmac.new(api_hash.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def generate_api_key() -> str:
    return "hrs_" + secrets.token_urlsafe(36)


def hash_api_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def sign_playback(file_id: str, key_id: str, expires_at: int, secret: str) -> str:
    payload = f"{file_id}:{key_id}:{expires_at}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def verify_playback(file_id: str, key_id: str, expires_at: int, signature: str, secret: str) -> bool:
    if expires_at <= int(time.time()):
        return False
    expected = sign_playback(file_id, key_id, expires_at, secret)
    return hmac.compare_digest(expected, signature)
