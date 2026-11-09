import os
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from cryptography.fernet import Fernet
from dotenv import load_dotenv


class ConfigurationError(RuntimeError):
    pass


def _integer_setting(name: str) -> int:
    value = os.getenv(name, "").strip()
    if not value:
        return 0
    try:
        return int(value)
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be an integer") from exc


def _admin_id_settings() -> tuple[int, ...]:
    value = os.getenv("ADMIN_IDS", "").strip()
    if not value:
        legacy_admin_id = _integer_setting("OWNER_ID") or _integer_setting("ADMIN_ID")
        return (legacy_admin_id,) if legacy_admin_id else ()
    try:
        admin_ids = tuple(dict.fromkeys(int(item.strip()) for item in value.split(",")))
    except ValueError as exc:
        raise ConfigurationError("ADMIN_IDS must be comma-separated Telegram user IDs") from exc
    if not admin_ids or any(admin_id < 1 for admin_id in admin_ids):
        raise ConfigurationError("ADMIN_IDS must contain positive Telegram user IDs")
    return admin_ids


@dataclass(frozen=True)
class Settings:
    api_id: int
    api_hash: str = field(repr=False)
    bot_token: str = field(repr=False)
    admin_id: int
    mongo_db_url: str = field(repr=False)
    storage_channel_id: int
    admin_ids: tuple[int, ...] = ()
    mongo_db_name: str = "telegram_cloud"
    encryption_key: str = field(default="", repr=False)
    deployment_mode: str = "polling"
    webhook_url: str = field(default="", repr=False)
    webhook_secret: str = field(default="", repr=False)
    port: int = 8000
    base_url: str = "http://localhost:8000"

    @classmethod
    def from_environment(cls) -> "Settings":
        load_dotenv()
        admin_ids = _admin_id_settings()
        return cls(
            api_id=_integer_setting("API_ID"),
            api_hash=os.getenv("API_HASH", "").strip(),
            bot_token=os.getenv("BOT_TOKEN", "").strip(),
            admin_id=admin_ids[0] if admin_ids else 0,
            mongo_db_url=(os.getenv("DATABASE_URL") or os.getenv("MONGO_URI") or os.getenv("MONGO_DB_URL", "")).strip(),
            storage_channel_id=_integer_setting("STORAGE_CHANNEL_ID"),
            admin_ids=admin_ids,
            mongo_db_name=os.getenv("DB_NAME", "telegram_cloud").strip(),
            encryption_key=os.getenv("ENCRYPTION_KEY", "").strip(),
            deployment_mode=os.getenv("DEPLOYMENT_MODE", "polling").strip().lower(),
            webhook_url=os.getenv("WEBHOOK_URL", "").strip().rstrip("/"),
            webhook_secret=os.getenv("WEBHOOK_SECRET", "").strip(),
            port=_integer_setting("PORT") or 8000,
            base_url=os.getenv("BASE_URL", "http://localhost:8000").strip().rstrip("/"),
        )

    def validate_runtime(self) -> None:
        missing = []
        for name, value in (
            ("API_ID", self.api_id),
            ("API_HASH", self.api_hash),
            ("BOT_TOKEN", self.bot_token),
            ("ADMIN_IDS", self.admin_ids or ((self.admin_id,) if self.admin_id else ())),
            ("DATABASE_URL", self.mongo_db_url),
            ("STORAGE_CHANNEL_ID", self.storage_channel_id),
            ("DB_NAME", self.mongo_db_name),
            ("ENCRYPTION_KEY", self.encryption_key),
        ):
            if not value:
                missing.append(name)
        if missing:
            raise ConfigurationError("Missing required environment variables: " + ", ".join(missing))
        if self.deployment_mode not in {"polling", "webhook"}:
            raise ConfigurationError("DEPLOYMENT_MODE must be polling or webhook")
        if self.port < 1 or self.port > 65535:
            raise ConfigurationError("PORT must be between 1 and 65535")
        if self.deployment_mode == "webhook":
            if not self.webhook_url or not self.webhook_secret:
                raise ConfigurationError("WEBHOOK_URL and WEBHOOK_SECRET are required in webhook mode")
            if not self.webhook_url.startswith("https://"):
                raise ConfigurationError("WEBHOOK_URL must use HTTPS")
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", self.webhook_secret):
                raise ConfigurationError("WEBHOOK_SECRET must be 1-256 letters, numbers, underscores, or hyphens")
        if self.api_id < 1:
            raise ConfigurationError("API_ID must be a positive integer")
        if not (self.admin_ids or self.admin_id):
            raise ConfigurationError("ADMIN_IDS must contain at least one Telegram user ID")
        if self.admin_ids and any(admin_id < 1 for admin_id in self.admin_ids):
            raise ConfigurationError("ADMIN_IDS must contain positive Telegram user IDs")
        if not self.mongo_db_url.startswith(("mongodb://", "mongodb+srv://")):
            raise ConfigurationError("MONGO_URI must be a mongodb:// or mongodb+srv:// URI")
        try:
            Fernet(self.encryption_key.encode("ascii"))
        except (UnicodeEncodeError, ValueError) as exc:
            raise ConfigurationError("ENCRYPTION_KEY must be a valid Fernet key") from exc

    def validate_mtproto(self) -> None:
        missing = []
        if not self.api_id:
            missing.append("API_ID")
        if not self.api_hash:
            missing.append("API_HASH")
        if missing:
            raise ConfigurationError("Missing required environment variables: " + ", ".join(missing))
        if self.api_id < 1:
            raise ConfigurationError("API_ID must be a positive integer")

    @property
    def session_directory(self) -> Path:
        return Path.home() / ".hr-stream"

    @property
    def user_session_path(self) -> Path:
        return self.session_directory / "user"

    @property
    def bot_session_path(self) -> Path:
        return self.session_directory / "bot"

    def prepare_session_directory(self) -> None:
        self.session_directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.session_directory, 0o700)


STREAM_CHUNK_SIZE = 524288
METADATA_CACHE_TTL_SECONDS = 15
MAX_STREAMS = 100
RATE_LIMIT_PER_MINUTE = 120
MAX_UPLOAD_BYTES = 2 * 1024**3
SIGNED_URL_TTL_SECONDS = 3600
DEFAULT_PUBLIC_BASE_URL = "http://localhost:8000"


@lru_cache
def get_settings() -> Settings:
    return Settings.from_environment()
