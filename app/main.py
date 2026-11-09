import asyncio
import html
import json
import logging
import os
import re
import time
import uuid
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlparse, urlsplit

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, Field
from cryptography.fernet import Fernet
from telethon import TelegramClient, events, functions, types

from app.admin_auth import require_admin
from app.cms import admin_router as cms_admin_router, public_router as cms_public_router
from app.course_bot import register_course_handlers
from app.config import (
    MAX_STREAMS,
    MAX_UPLOAD_BYTES,
    METADATA_CACHE_TTL_SECONDS,
    DEFAULT_PUBLIC_BASE_URL,
    RATE_LIMIT_PER_MINUTE,
    SIGNED_URL_TTL_SECONDS,
    STREAM_CHUNK_SIZE,
    get_settings,
)
from app.database import connect_database
from app.login import get_user_client, load_saved_user_client, register_login_handlers
from app.ranges import InvalidRange, parse_range_header
from app.security import (
    derive_admin_token,
    derive_playback_secret,
    derive_webhook_secret,
    create_owner_playback_url,
    create_owner_permanent_url,
    generate_api_key,
    hash_api_key,
    sign_playback,
    verify_playback,
)
from app.telegram_api import TelegramBotAPI
from app.telegram_storage import TelegramStorage
from app.topic_archive import register_topic_archive_handlers
from app.webhook import router as telegram_webhook_router

settings = get_settings()


def user_can_upload(user_record: dict | None, user_id: int, admin_ids: int | tuple[int, ...]) -> bool:
    if user_record and user_record.get("banned"):
        return False
    authorized_admin_ids = (admin_ids,) if isinstance(admin_ids, int) else admin_ids
    return user_id in authorized_admin_ids or bool(user_record and user_record.get("upload_authorized"))


class StructuredFormatter(logging.Formatter):
    def format(self, record):
        excluded = {
            "args", "asctime", "created", "exc_info", "exc_text", "filename", "funcName", "levelname",
            "levelno", "lineno", "message", "module", "msecs", "msg", "name", "pathname", "process",
            "processName", "relativeCreated", "stack_info", "thread", "threadName",
        }
        payload = {
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        payload.update({key: value for key, value in record.__dict__.items() if key not in excluded and not key.startswith("_")})
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


logging.basicConfig(level=logging.INFO, handlers=[logging.StreamHandler()], force=True)
for handler in logging.getLogger().handlers:
    handler.setFormatter(StructuredFormatter())
logger = logging.getLogger("hr_stream")
START_COMMAND_PATTERN = r"^/start(?:@\w+)?(?:\s+.*)?$"


class KeyCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    permissions: list[str] = Field(default_factory=lambda: ["stream", "read"])
    owner_id: int | None = None
    allowed_file_ids: list[str] = Field(default_factory=list)
    allowed_domains: list[str] = Field(default_factory=list)
    request_limit_per_minute: int = Field(default=60, ge=1, le=10000)
    expires_at: datetime | None = None


class PublicBaseUrlRequest(BaseModel):
    public_base_url: str = Field(min_length=8, max_length=512)


class SlidingLimiter:
    def __init__(self):
        self._events: dict[str, list[float]] = {}
        self._lock = asyncio.Lock()

    async def allow(self, identity: str, limit: int, window: int = 60) -> bool:
        now = time.monotonic()
        async with self._lock:
            events_for_key = [stamp for stamp in self._events.get(identity, []) if now - stamp < window]
            if len(events_for_key) >= limit:
                self._events[identity] = events_for_key
                return False
            events_for_key.append(now)
            self._events[identity] = events_for_key
            return True


class MetadataCache:
    def __init__(self, ttl_seconds: int, max_entries: int = 512):
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self.entries = OrderedDict()

    def get(self, file_id: str):
        entry = self.entries.get(file_id)
        if not entry:
            return None
        expires_at, record = entry
        if expires_at <= time.monotonic():
            self.entries.pop(file_id, None)
            return None
        self.entries.move_to_end(file_id)
        return record

    def set(self, file_id: str, record: dict) -> None:
        if self.ttl_seconds <= 0:
            return
        self.entries[file_id] = (time.monotonic() + self.ttl_seconds, record)
        self.entries.move_to_end(file_id)
        while len(self.entries) > self.max_entries:
            self.entries.popitem(last=False)

    def pop(self, file_id: str) -> None:
        self.entries.pop(file_id, None)


async def get_file_record(request: Request, file_id: str) -> dict | None:
    record = request.app.state.metadata_cache.get(file_id)
    if record is None:
        record = await request.app.state.database.files.find_one({"file_id": file_id})
        if record:
            request.app.state.metadata_cache.set(file_id, record)
    return record


def public_file(record: dict) -> dict:
    return {
        "file_id": record["file_id"],
        "filename": record["filename"],
        "file_size": record["file_size"],
        "mime_type": record["mime_type"],
        "uploaded_at": record["uploaded_at"].isoformat(),
    }


def validate_public_base_url(value: str) -> str:
    value = value.strip().rstrip("/")
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        parsed.port
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Invalid public base URL") from exc
    local_hosts = {"localhost", "127.0.0.1", "::1"}
    if (
        parsed.scheme not in {"http", "https"}
        or not hostname
        or parsed.username
        or parsed.password
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
        or (parsed.scheme != "https" and hostname not in local_hosts)
    ):
        raise HTTPException(status_code=422, detail="Use an HTTPS origin (HTTP is allowed only for localhost)")
    return value


async def public_base_url(database) -> str:
    setting = await database.system_settings.find_one({"_id": "public_base_url"})
    return setting.get("value", settings.base_url) if setting else settings.base_url


def upload_confirmation(
    record: dict,
    stream_url: str,
    base_url: str,
    download_url: str | None = None,
    permanent: bool = False,
) -> str:
    public_url_notice = (
        "\nSet the deployed HTTPS origin in the admin dashboard before sharing this link."
        if base_url == DEFAULT_PUBLIC_BASE_URL
        else ""
    )
    link_label = "Player URL (permanent)" if permanent else "Stream URL (expires in 1 hour)"
    message = (
        f"Stored: {record['filename']} ({record['file_size']} bytes)\n"
        f"File ID: {record['file_id']}\n{link_label}: {stream_url}"
    )
    if download_url:
        message += f"\nDownload URL: {download_url}"
    return message + public_url_notice


def _is_expired(expires_at: datetime | None, now: datetime | None = None) -> bool:
    if not expires_at:
        return False
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return expires_at <= (now or datetime.now(timezone.utc))


def _check_file_access(key_record: dict, file_record: dict) -> None:
    owner_id = key_record.get("owner_id")
    if owner_id is not None and file_record.get("owner_id") != owner_id:
        raise HTTPException(status_code=403, detail="File is outside this API key's scope")
    allowed_file_ids = key_record.get("allowed_file_ids", [])
    if allowed_file_ids and file_record.get("file_id") not in allowed_file_ids:
        raise HTTPException(status_code=403, detail="File is outside this API key's scope")


def _domain_allowed(request: Request, allowed_domains: list[str]) -> bool:
    if not allowed_domains:
        return True
    origin = request.headers.get("origin") or request.headers.get("referer")
    hostname = (urlparse(origin).hostname or "").lower() if origin else ""
    return any(hostname == domain.lower().lstrip(".") or hostname.endswith("." + domain.lower().lstrip(".")) for domain in allowed_domains)


async def _api_key_from_request(request: Request) -> dict:
    raw_key = request.headers.get("x-api-key")
    authorization = request.headers.get("authorization", "")
    if not raw_key and authorization.lower().startswith("bearer "):
        raw_key = authorization[7:].strip()
    if not raw_key:
        raise HTTPException(status_code=401, detail="API key required")

    database = request.app.state.database
    key_record = await database.api_keys.find_one({"key_hash": hash_api_key(raw_key), "revoked": {"$ne": True}})
    if not key_record:
        raise HTTPException(status_code=401, detail="Invalid API key")
    now = datetime.now(timezone.utc)
    expires_at = key_record.get("expires_at")
    if _is_expired(expires_at, now):
        raise HTTPException(status_code=401, detail="API key expired")
    owner_id = key_record.get("owner_id")
    if owner_id is not None:
        user = await database.users.find_one({"telegram_user_id": owner_id}, {"banned": 1, "api_access": 1})
        if user and (user.get("banned") or user.get("api_access") is False):
            raise HTTPException(status_code=403, detail="User API access is disabled")
    if not _domain_allowed(request, key_record.get("allowed_domains", [])):
        raise HTTPException(status_code=403, detail="Origin is not allowed")
    if not await request.app.state.limiter.allow(
        key_record["key_id"], key_record.get("request_limit_per_minute", RATE_LIMIT_PER_MINUTE)
    ):
        raise HTTPException(status_code=429, detail="API key rate limit exceeded")
    await database.api_keys.update_one({"_id": key_record["_id"]}, {"$set": {"last_used_at": now}, "$inc": {"request_count": 1}})
    date = now.strftime("%Y-%m-%d")
    await database.usage_statistics.update_one(
        {"date": date, "kind": "api_request", "key_id": key_record["key_id"]},
        {"$inc": {"count": 1}, "$setOnInsert": {"created_at": now}},
        upsert=True,
    )
    return key_record


async def authorize(request: Request, permission: str, file_id: str | None = None, allow_signed: bool = False) -> dict:
    signed_parameters = {"key", "owner", "expires", "permanent", "sig"}.intersection(request.query_params.keys())
    if allow_signed and signed_parameters:
        owner_value = request.query_params.get("owner")
        expires = request.query_params.get("expires", "")
        signature = request.query_params.get("sig", "")
        if owner_value is not None:
            try:
                owner_id = int(owner_value)
                expiry = int(expires)
            except ValueError:
                raise HTTPException(status_code=401, detail="Invalid or expired playback link")
            permanent = request.query_params.get("permanent") == "1"
            if permanent != (expiry == 0):
                raise HTTPException(status_code=401, detail="Invalid or expired playback link")
            owner_key = f"owner:{owner_id}"
            if not verify_playback(
                file_id or "", owner_key, expiry, signature, derive_playback_secret(settings.api_hash, settings.bot_token)
            ):
                raise HTTPException(status_code=401, detail="Invalid or expired playback link")
            user = await request.app.state.database.users.find_one(
                {"telegram_user_id": owner_id}, {"banned": 1, "api_access": 1}
            )
            if user and (user.get("banned") or user.get("api_access") is False):
                raise HTTPException(status_code=403, detail="User playback access is disabled")
            if not await request.app.state.limiter.allow(owner_key, RATE_LIMIT_PER_MINUTE):
                raise HTTPException(status_code=429, detail="Playback rate limit exceeded")
            now = datetime.now(timezone.utc)
            await request.app.state.database.usage_statistics.update_one(
                {"date": now.strftime("%Y-%m-%d"), "kind": "api_request", "key_id": owner_key},
                {"$inc": {"count": 1}, "$setOnInsert": {"created_at": now}},
                upsert=True,
            )
            return {
                "key_id": owner_key,
                "owner_id": owner_id,
                "permissions": ["stream"],
                "allowed_file_ids": [file_id],
            }
        key_id = request.query_params.get("key")
        try:
            expiry = int(expires)
        except ValueError:
            expiry = 0
        if key_id and verify_playback(
            file_id or "", key_id, expiry, signature, derive_playback_secret(settings.api_hash, settings.bot_token)
        ):
            record = await request.app.state.database.api_keys.find_one({"key_id": key_id, "revoked": {"$ne": True}})
            if record and not _is_expired(record.get("expires_at")):
                if permission in record.get("permissions", []) and _domain_allowed(request, record.get("allowed_domains", [])):
                    if file_id is None or not record.get("allowed_file_ids") or file_id in record["allowed_file_ids"]:
                        if not await request.app.state.limiter.allow(
                            record["key_id"], record.get("request_limit_per_minute", RATE_LIMIT_PER_MINUTE)
                        ):
                            raise HTTPException(status_code=429, detail="API key rate limit exceeded")
                        await request.app.state.database.api_keys.update_one(
                            {"_id": record["_id"]}, {"$set": {"last_used_at": datetime.now(timezone.utc)}, "$inc": {"request_count": 1}}
                        )
                        now = datetime.now(timezone.utc)
                        await request.app.state.database.usage_statistics.update_one(
                            {"date": now.strftime("%Y-%m-%d"), "kind": "api_request", "key_id": record["key_id"]},
                            {"$inc": {"count": 1}, "$setOnInsert": {"created_at": now}},
                            upsert=True,
                        )
                        return record
        raise HTTPException(status_code=401, detail="Invalid or expired playback link")

    key_record = await _api_key_from_request(request)
    if permission not in key_record.get("permissions", []):
        raise HTTPException(status_code=403, detail="API key lacks the required permission")
    if file_id and key_record.get("allowed_file_ids") and file_id not in key_record["allowed_file_ids"]:
        raise HTTPException(status_code=403, detail="File is outside this API key's scope")
    return key_record


def create_api_key(database, payload: KeyCreateRequest) -> tuple[str, dict]:
    raw_key = generate_api_key()
    record = {
        "key_id": uuid.uuid4().hex,
        "key_hash": hash_api_key(raw_key),
        "name": payload.name,
        "permissions": sorted(set(payload.permissions)),
        "owner_id": payload.owner_id,
        "allowed_file_ids": list(set(payload.allowed_file_ids)),
        "allowed_domains": [domain.strip().lower() for domain in payload.allowed_domains],
        "request_limit_per_minute": payload.request_limit_per_minute,
        "expires_at": payload.expires_at,
        "created_at": datetime.now(timezone.utc),
        "revoked": False,
        "request_count": 0,
    }
    return raw_key, record


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings.validate_runtime()
    settings.prepare_session_directory()
    cipher = Fernet(settings.encryption_key.encode("ascii"))
    mongo_client, database = await connect_database(settings.mongo_db_url, settings.mongo_db_name)
    now = datetime.now(timezone.utc)
    if settings.admin_id:
        await database.admins.update_one(
            {"telegram_user_id": settings.admin_id},
            {"$setOnInsert": {
                "role": "super_admin",
                "permissions": ["*"],
                "active": True,
                "created_at": now,
                "created_by": settings.admin_id,
            }},
            upsert=True,
        )
    telegram_client = None
    telegram_api = None
    if settings.deployment_mode == "polling":
        telegram_api = TelegramBotAPI(settings.bot_token)
        try:
            await telegram_api.delete_webhook()
        except Exception:
            mongo_client.close()
            raise
        finally:
            await telegram_api.close()
            telegram_api = None
        telegram_client = TelegramClient(str(settings.bot_session_path), settings.api_id, settings.api_hash)
        try:
            await telegram_client.start(bot_token=settings.bot_token)
            try:
                await configure_bot_commands(telegram_client)
            except Exception:
                logger.exception("Could not register Telegram command menu")
            session_file = Path(f"{settings.bot_session_path}.session")
            if session_file.exists():
                os.chmod(session_file, 0o600)
        except Exception:
            await telegram_client.disconnect()
            mongo_client.close()
            raise
    else:
        telegram_api = TelegramBotAPI(settings.bot_token)
        try:
            await telegram_api.set_webhook(settings.webhook_url, derive_webhook_secret(settings.bot_token))
            await telegram_api.set_commands([
                {"command": "start", "description": "Open your storage"},
                {"command": "help", "description": "Show available commands"},
                {"command": "stats", "description": "Show file statistics"},
                {"command": "delete", "description": "Delete a stored file"},
                {"command": "status", "description": "Show service status"},
                {"command": "broadcast", "description": "Owner: broadcast a message"},
            ])
        except Exception:
            await telegram_api.close()
            mongo_client.close()
            raise

    storage = TelegramStorage(telegram_client or telegram_api, None, settings.storage_channel_id, MAX_UPLOAD_BYTES)
    storage.database = database
    app.state.mongo_client = mongo_client
    app.state.database = database
    app.state.telegram_client = telegram_client
    app.state.telegram_api = telegram_api
    app.state.webhook_tasks = set()
    app.state.webhook_upload_lock = asyncio.Lock()
    app.state.user_client = None
    app.state.mtproto_available = False
    app.state.session_cipher = cipher
    app.state.session_lock = asyncio.Lock()
    app.state.storage = storage
    app.state.limiter = SlidingLimiter()
    app.state.metadata_cache = MetadataCache(METADATA_CACHE_TTL_SECONDS)
    app.state.stream_semaphore = asyncio.Semaphore(MAX_STREAMS)
    app.state.upload_tasks = {}
    try:
        user_client = await load_saved_user_client(database, settings, cipher)
    except RuntimeError:
        logger.warning("Stored Telegram user session could not be started; use /logout then /login to reset it")
        user_client = None
    if user_client:
        app.state.user_client = user_client
        app.state.mtproto_available = True
        storage.mtproto_client = user_client
    if telegram_client:
        register_bot_handlers(app)
    logger.info("Service started")
    try:
        yield
    finally:
        if telegram_client:
            await telegram_client.disconnect()
        if telegram_api:
            await telegram_api.close()
        user_client = get_user_client(app)
        if user_client:
            await user_client.disconnect()
        mongo_client.close()


app = FastAPI(title="hr-stream", version="1.0.0", lifespan=lifespan)
app.include_router(cms_admin_router)
app.include_router(cms_public_router)
app.include_router(telegram_webhook_router)


async def configure_bot_commands(client: TelegramClient) -> None:
    commands = [
        types.BotCommand(command="start", description="Open your storage dashboard"),
        types.BotCommand(command="help", description="Show available commands"),
        types.BotCommand(command="upload", description="Upload a file"),
        types.BotCommand(command="mystorage", description="List your stored files"),
        types.BotCommand(command="search", description="Search your stored files"),
        types.BotCommand(command="delete", description="Delete one of your files"),
        types.BotCommand(command="stats", description="Show your storage statistics"),
        types.BotCommand(command="broadcast", description="Admin: broadcast a message"),
        types.BotCommand(command="cancel", description="Cancel the active upload"),
        types.BotCommand(command="courses", description="Browse published courses"),
        types.BotCommand(command="continue", description="Continue recent course content"),
        types.BotCommand(command="update", description="Update topics (chat admins only)"),
        types.BotCommand(command="login", description="Admin: log in to the user account"),
        types.BotCommand(command="logout", description="Admin: log out the user account"),
        types.BotCommand(command="status", description="Admin: show login status"),
        types.BotCommand(command="resend", description="Admin: resend the login code"),
    ]
    await client(
        functions.bots.SetBotCommandsRequest(
            scope=types.BotCommandScopeDefault(),
            lang_code="",
            commands=commands,
        )
    )


@app.get("/", include_in_schema=False)
async def root():
    return RedirectResponse(url="/admin", status_code=307)


@app.get("/admin", include_in_schema=False)
async def admin_page():
    return FileResponse(Path(__file__).parent / "static" / "admin.html")


@app.get("/admin/courses", include_in_schema=False)
async def courses_admin_page():
    return FileResponse(Path(__file__).parent / "static" / "courses.html")


@app.get("/learn", include_in_schema=False)
async def public_course_page():
    return FileResponse(Path(__file__).parent / "static" / "learn.html")


@app.get("/watch/{file_id}", include_in_schema=False)
async def watch_page(file_id: str, request: Request):
    if request.query_params.get("permanent") != "1":
        raise HTTPException(status_code=401, detail="A signed playback link is required")
    key_record = await authorize(request, "stream", file_id, allow_signed=True)
    owner_id = key_record.get("owner_id")
    signature = request.query_params.get("sig", "")
    if owner_id is None or not signature:
        raise HTTPException(status_code=401, detail="A signed playback link is required")
    record = await get_file_record(request, file_id)
    if not record:
        raise HTTPException(status_code=404, detail="File not found")
    _check_file_access(key_record, record)
    query = f"owner={owner_id}&expires=0&permanent=1&sig={signature}"
    stream_url = f"/api/v1/stream/{quote(file_id)}?{query}"
    download_url = f"{stream_url}&download=1"
    template = (Path(__file__).parent / "static" / "player.html").read_text(encoding="utf-8")
    page = template.replace("{{FILENAME}}", html.escape(record["filename"], quote=True))
    page = page.replace("{{STREAM_URL}}", html.escape(stream_url, quote=True))
    page = page.replace("{{DOWNLOAD_URL}}", html.escape(download_url, quote=True))
    return HTMLResponse(page, headers={"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"})


@app.get("/health")
async def health(request: Request):
    database = getattr(request.app.state, "database", None)
    if database is None:
        return JSONResponse({"status": "starting"}, status_code=503)
    try:
        await database.command("ping")
    except Exception:
        return JSONResponse({"status": "unavailable"}, status_code=503)
    return {"status": "ok"}


@app.get("/api/v1/info/{file_id}")
async def file_info(file_id: str, request: Request):
    key_record = await authorize(request, "read", file_id)
    record = await get_file_record(request, file_id)
    if not record:
        raise HTTPException(status_code=404, detail="File not found")
    _check_file_access(key_record, record)
    return public_file(record)


@app.get("/api/v1/files")
async def list_files(request: Request, limit: int = 100, offset: int = 0):
    key_record = await authorize(request, "read")
    limit = min(max(limit, 1), 500)
    query = {}
    if key_record.get("owner_id") is not None:
        query["owner_id"] = key_record["owner_id"]
    if key_record.get("allowed_file_ids"):
        query["file_id"] = {"$in": key_record["allowed_file_ids"]}
    cursor = request.app.state.database.files.find(query).sort("uploaded_at", -1).skip(max(offset, 0)).limit(limit)
    return {"files": [public_file(record) async for record in cursor], "limit": limit, "offset": max(offset, 0)}


@app.get("/api/v1/stream/{file_id}")
async def stream_file(file_id: str, request: Request):
    key_record = await authorize(request, "stream", file_id, allow_signed=True)
    if not request.app.state.mtproto_available:
        raise HTTPException(status_code=503, detail="MTProto is logged out; authenticate again and restart the service")
    record = await get_file_record(request, file_id)
    if not record:
        raise HTTPException(status_code=404, detail="File not found")
    _check_file_access(key_record, record)
    size = int(record["file_size"])
    try:
        start, end = parse_range_header(request.headers.get("range"), size)
    except InvalidRange:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{size}", "Accept-Ranges": "bytes"})
    partial = request.headers.get("range") is not None
    length = max(0, end - start + 1) if size else 0
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(length),
        "Content-Disposition": f"{'attachment' if request.query_params.get('download') == '1' else 'inline'}; filename*=UTF-8''{quote(record['filename'])}",
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    }
    if partial:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    status_code = 206 if partial else 200
    session_id = uuid.uuid4().hex
    database = request.app.state.database
    if request.method == "HEAD":
        return Response(status_code=status_code, media_type=record["mime_type"], headers=headers)
    if request.app.state.stream_semaphore.locked():
        raise HTTPException(status_code=503, detail="Streaming capacity reached")
    await request.app.state.stream_semaphore.acquire()
    created_at = datetime.now(timezone.utc)
    try:
        await database.streaming_sessions.insert_one({
            "session_id": session_id,
            "file_id": file_id,
            "key_id": key_record["key_id"],
            "started_at": created_at,
            "expires_at": datetime.fromtimestamp(created_at.timestamp() + 86400, timezone.utc),
            "bytes_served": 0,
            "status": "active",
        })
    except Exception:
        request.app.state.stream_semaphore.release()
        raise

    async def content():
        served = 0
        status = "completed"
        try:
            async for chunk in request.app.state.storage.iter_file(record, start, length, STREAM_CHUNK_SIZE):
                if await request.is_disconnected():
                    status = "disconnected"
                    break
                served += len(chunk)
                yield chunk
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        except Exception:
            status = "error"
            logger.exception("Telegram stream failed", extra={"file_id": file_id, "session_id": session_id})
            raise
        finally:
            await database.streaming_sessions.update_one(
                {"session_id": session_id},
                {"$set": {"status": status, "ended_at": datetime.now(timezone.utc), "bytes_served": served}},
            )
            if served:
                await database.usage_statistics.update_one(
                    {"date": datetime.now(timezone.utc).strftime("%Y-%m-%d"), "kind": "bandwidth"},
                    {"$inc": {"bytes": served}, "$setOnInsert": {"created_at": datetime.now(timezone.utc)}},
                    upsert=True,
                )
            request.app.state.stream_semaphore.release()

    return StreamingResponse(content(), status_code=status_code, media_type=record["mime_type"], headers=headers)


@app.head("/api/v1/stream/{file_id}")
async def head_stream_file(file_id: str, request: Request):
    return await stream_file(file_id, request)


@app.post("/api/v1/playback/{file_id}")
async def create_playback_url(file_id: str, request: Request):
    key_record = await authorize(request, "stream", file_id)
    record = await get_file_record(request, file_id)
    if not record:
        raise HTTPException(status_code=404, detail="File not found")
    _check_file_access(key_record, record)
    expires = int(time.time()) + SIGNED_URL_TTL_SECONDS
    signature = sign_playback(
        file_id, key_record["key_id"], expires, derive_playback_secret(settings.api_hash, settings.bot_token)
    )
    url = f"{str(request.base_url).rstrip('/')}/api/v1/stream/{quote(file_id)}?key={key_record['key_id']}&expires={expires}&sig={signature}"
    return {"url": url, "expires_at": datetime.fromtimestamp(expires, timezone.utc).isoformat()}


@app.post("/api/v1/admin/playback/{file_id}")
async def admin_playback_url(file_id: str, request: Request):
    await require_admin(request, "files.view")
    if not request.app.state.mtproto_available:
        raise HTTPException(status_code=503, detail="MTProto is logged out; authenticate again and restart the service")
    record = await get_file_record(request, file_id)
    if not record:
        raise HTTPException(status_code=404, detail="File not found")
    expires = int(time.time()) + SIGNED_URL_TTL_SECONDS
    url = create_owner_playback_url(
        file_id,
        int(record["owner_id"]),
        str(request.base_url),
        expires,
        derive_playback_secret(settings.api_hash, settings.bot_token),
    )
    return {
        "url": url,
        "filename": record["filename"],
        "mime_type": record["mime_type"],
        "file_size": record["file_size"],
        "expires_at": datetime.fromtimestamp(expires, timezone.utc).isoformat(),
    }


@app.post("/api/v1/admin/api-keys")
async def admin_create_key(payload: KeyCreateRequest, request: Request):
    await require_admin(request)
    valid_permissions = {"stream", "read"}
    if not payload.permissions or not set(payload.permissions).issubset(valid_permissions):
        raise HTTPException(status_code=422, detail="Permissions must be one or more of: stream, read")
    if payload.owner_id is None and not payload.allowed_file_ids:
        raise HTTPException(status_code=422, detail="Set owner_id or allowed_file_ids to scope this key")
    raw_key, record = create_api_key(request.app.state.database, payload)
    await request.app.state.database.api_keys.insert_one(record)
    return {"key": raw_key, "key_id": record["key_id"], "name": record["name"], "permissions": record["permissions"]}


@app.get("/api/v1/admin/api-keys")
async def admin_list_keys(request: Request):
    await require_admin(request)
    cursor = request.app.state.database.api_keys.find({}, {"key_hash": 0}).sort("created_at", -1)
    records = []
    async for record in cursor:
        record["_id"] = str(record["_id"])
        records.append(record)
    return {"api_keys": records}


@app.delete("/api/v1/admin/api-keys/{key_id}")
async def admin_revoke_key(key_id: str, request: Request):
    await require_admin(request)
    result = await request.app.state.database.api_keys.update_one({"key_id": key_id}, {"$set": {"revoked": True, "revoked_at": datetime.now(timezone.utc)}})
    if not result.matched_count:
        raise HTTPException(status_code=404, detail="API key not found")
    return {"revoked": True, "key_id": key_id}


@app.post("/api/v1/admin/api-keys/{key_id}/regenerate")
async def admin_regenerate_key(key_id: str, request: Request):
    await require_admin(request)
    old = await request.app.state.database.api_keys.find_one({"key_id": key_id, "revoked": {"$ne": True}})
    if not old:
        raise HTTPException(status_code=404, detail="Active API key not found")
    await request.app.state.database.api_keys.update_one({"_id": old["_id"]}, {"$set": {"revoked": True, "revoked_at": datetime.now(timezone.utc)}})
    raw_key = generate_api_key()
    old.update({
        "key_id": uuid.uuid4().hex,
        "key_hash": hash_api_key(raw_key),
        "created_at": datetime.now(timezone.utc),
        "revoked": False,
        "request_count": 0,
        "last_used_at": None,
    })
    old.pop("_id", None)
    await request.app.state.database.api_keys.insert_one(old)
    return {"key": raw_key, "key_id": old["key_id"], "name": old["name"]}


@app.get("/api/v1/admin/dashboard")
async def admin_dashboard(request: Request):
    await require_admin(request)
    database = request.app.state.database
    file_stats = await database.files.aggregate([{"$group": {"_id": None, "count": {"$sum": 1}, "bytes": {"$sum": "$file_size"}}}]).to_list(1)
    now = datetime.now(timezone.utc)
    active_sessions = await database.streaming_sessions.count_documents({"status": "active", "started_at": {"$gte": datetime.fromtimestamp(now.timestamp() - 3600, timezone.utc)}})
    active_users = await database.users.count_documents({"last_seen_at": {"$gte": datetime.fromtimestamp(now.timestamp() - 30 * 86400, timezone.utc)}})
    usage = await database.usage_statistics.find({"kind": "bandwidth"}).to_list(10000)
    api_requests = await database.usage_statistics.find({"kind": "api_request"}).to_list(10000)
    recent_activity = await database.activity_logs.find({}, {"_id": 0}).sort("created_at", -1).limit(10).to_list(10)
    return {
        "users": await database.users.count_documents({}),
        "active_users_30d": active_users,
        "files": file_stats[0]["count"] if file_stats else 0,
        "telegram_storage_bytes": file_stats[0]["bytes"] if file_stats else 0,
        "videos": await database.contents.count_documents({"kind": "video"}),
        "documents": await database.contents.count_documents({"kind": {"$in": ["pdf", "document", "zip"]}}),
        "courses": await database.courses.count_documents({}),
        "subjects": await database.subjects.count_documents({}),
        "chapters": await database.chapters.count_documents({}),
        "bandwidth_served_bytes": sum(item.get("bytes", 0) for item in usage),
        "active_streams": active_sessions,
        "api_requests": sum(item.get("count", 0) for item in api_requests),
        "recent_activity": recent_activity,
        "api_keys": await database.api_keys.count_documents({"revoked": {"$ne": True}}),
        "upload_history": await database.upload_logs.count_documents({"created_at": {"$gte": datetime.fromtimestamp(now.timestamp() - 86400, timezone.utc)}}),
    }


@app.get("/api/v1/admin/settings")
async def admin_get_settings(request: Request):
    await require_admin(request)
    return {"public_base_url": await public_base_url(request.app.state.database)}


@app.put("/api/v1/admin/settings")
async def admin_update_settings(payload: PublicBaseUrlRequest, request: Request):
    await require_admin(request)
    value = validate_public_base_url(payload.public_base_url)
    await request.app.state.database.system_settings.update_one(
        {"_id": "public_base_url"},
        {"$set": {"value": value, "updated_at": datetime.now(timezone.utc)}},
        upsert=True,
    )
    return {"public_base_url": value}


@app.get("/api/v1/admin/users")
async def admin_users(request: Request, limit: int = 100):
    await require_admin(request)
    cursor = request.app.state.database.users.find({}, {"_id": 0}).sort("created_at", -1).limit(min(max(limit, 1), 500))
    return {"users": [user async for user in cursor]}


@app.get("/api/v1/admin/files")
async def admin_files(request: Request, limit: int = 100):
    await require_admin(request)
    cursor = request.app.state.database.files.find({}).sort("uploaded_at", -1).limit(min(max(limit, 1), 500))
    return {"files": [public_file(record) async for record in cursor]}


@app.get("/api/v1/admin/upload-history")
async def admin_upload_history(request: Request, limit: int = 100):
    await require_admin(request)
    cursor = request.app.state.database.upload_logs.find({}, {"_id": 0}).sort("created_at", -1).limit(min(max(limit, 1), 500))
    return {"uploads": [item async for item in cursor]}


@app.delete("/api/v1/admin/files/{file_id}")
async def admin_delete_file(file_id: str, request: Request):
    await require_admin(request)
    if not request.app.state.mtproto_available:
        raise HTTPException(status_code=503, detail="MTProto is logged out; authenticate again and restart the service")
    record = await request.app.state.database.files.find_one({"file_id": file_id})
    if not record:
        raise HTTPException(status_code=404, detail="File not found")
    try:
        await request.app.state.user_client.delete_messages(record["chat_id"], record["message_id"])
    except Exception:
        logger.exception("Admin could not delete Telegram storage message", extra={"file_id": file_id})
        raise HTTPException(status_code=502, detail="Telegram could not delete the stored message")
    await request.app.state.database.files.delete_one({"file_id": file_id})
    request.app.state.metadata_cache.pop(file_id)
    await request.app.state.database.api_keys.update_many(
        {"allowed_file_ids": file_id}, {"$pull": {"allowed_file_ids": file_id}}
    )
    return {"deleted": True, "file_id": file_id}


def register_bot_handlers(application: FastAPI) -> None:
    client = application.state.telegram_client
    database = application.state.database
    register_login_handlers(client, application, database, settings, application.state.session_cipher)

    async def ensure_user(user_id: int, username: str | None):
        now = datetime.now(timezone.utc)
        await database.users.update_one(
            {"telegram_user_id": user_id},
            {"$set": {"username": username, "last_seen_at": now}, "$setOnInsert": {"created_at": now}},
            upsert=True,
        )

    @client.on(events.NewMessage(pattern=START_COMMAND_PATTERN, incoming=True))
    async def start_handler(event):
        await ensure_user(event.sender_id, getattr(await event.get_sender(), "username", None))
        await event.reply("Welcome to your Telegram cloud storage. Send me a file to store it, or use /help for commands.")

    @client.on(events.NewMessage(pattern=r"^/help(?:@\w+)?$", incoming=True))
    async def help_handler(event):
        message = "Commands: /upload, /mystorage, /search query, /delete FILE_ID, /stats, /cancel, /courses, /continue, /update (chat admins only), /help."
        admin_ids = settings.admin_ids or ((settings.admin_id,) if settings.admin_id else ())
        if event.is_private and event.sender_id in admin_ids:
            message += " Admin: /login, /logout, /status, /resend, /broadcast message."
            if event.sender_id == settings.admin_id:
                message += " Super-admin: /admin_token, /course_new, /course_publish, /subject_new."
        await event.reply(message)

    @client.on(events.NewMessage(pattern=r"^/admin_token(?:@\w+)?$", incoming=True))
    async def admin_token_handler(event):
        if not event.is_private or event.sender_id != settings.admin_id:
            return
        token = derive_admin_token(settings.bot_token, settings.admin_id)
        await event.reply(f"Admin dashboard token. Keep this private:\n{token}")

    @client.on(events.NewMessage(pattern=r"^/upload(?:@\w+)?$", incoming=True))
    async def upload_handler(event):
        if not application.state.mtproto_available:
            await event.reply("Please /login first to enable uploads.")
            return
        user_record = await database.users.find_one({"telegram_user_id": event.sender_id})
        if not user_can_upload(user_record, event.sender_id, settings.admin_ids or settings.admin_id):
            await event.reply("This account is not authorized to upload. Ask the administrator for upload access.")
            return
        await event.reply("Send the file as a document, video, audio file, or photo. Upload size is subject to Telegram limits and the server configuration.")

    @client.on(events.NewMessage(pattern=r"^/mystorage(?:@\w+)?$", incoming=True))
    async def list_handler(event):
        cursor = database.files.find({"owner_id": event.sender_id}).sort("uploaded_at", -1).limit(20)
        rows = [f"{item['file_id']} | {item['filename']} | {item['file_size']} bytes" async for item in cursor]
        await event.reply("\n".join(rows) if rows else "No stored files yet.")

    @client.on(events.NewMessage(pattern=r"^/search(?:@\w+)?(?:\s+(.+))?$", incoming=True))
    async def search_handler(event):
        term = event.pattern_match.group(1)
        if not term:
            await event.reply("Usage: /search words")
            return
        cursor = database.files.find({"owner_id": event.sender_id, "filename": {"$regex": re.escape(term[:100]), "$options": "i"}}).limit(20)
        rows = [f"{item['file_id']} | {item['filename']}" async for item in cursor]
        await event.reply("\n".join(rows) if rows else "No matching files.")

    @client.on(events.NewMessage(pattern=r"^/delete(?:@\w+)?\s+([a-fA-F0-9]{32})$", incoming=True))
    async def delete_handler(event):
        if not event.is_private:
            return
        file_id = event.pattern_match.group(1)
        query = {"file_id": file_id}
        if event.sender_id not in (settings.admin_ids or ((settings.admin_id,) if settings.admin_id else ())):
            query["owner_id"] = event.sender_id
        record = await database.files.find_one(query)
        if not record:
            await event.reply("File not found in your storage.")
            return
        try:
            await client.delete_messages(record["chat_id"], record["message_id"])
        except Exception:
            logger.exception("Could not remove Telegram storage message", extra={"file_id": file_id})
            await event.reply("Telegram could not delete this file. It remains in your catalog.")
            return
        await database.files.delete_one({"file_id": file_id, "owner_id": event.sender_id})
        application.state.metadata_cache.pop(file_id)
        await event.reply("File deleted.")

    @client.on(events.NewMessage(pattern=r"^/stats(?:@\w+)?$", incoming=True))
    async def stats_handler(event):
        count = await database.files.count_documents({"owner_id": event.sender_id})
        stats = await database.files.aggregate([
            {"$match": {"owner_id": event.sender_id}},
            {"$group": {"_id": None, "bytes": {"$sum": "$file_size"}}},
        ]).to_list(1)
        await event.reply(f"Files: {count}\nStored bytes: {stats[0]['bytes'] if stats else 0}")

    @client.on(events.NewMessage(pattern=r"^/broadcast(?:@\w+)?(?:\s+(.+))?$", incoming=True))
    async def broadcast_handler(event):
        admin_ids = settings.admin_ids or ((settings.admin_id,) if settings.admin_id else ())
        if not event.is_private or event.sender_id not in admin_ids:
            return
        announcement = (event.pattern_match.group(1) or "").strip()
        if not announcement:
            await event.reply("Usage: /broadcast message")
            return
        await event.reply("Broadcast started.")
        delivered = 0
        failed = 0
        async for user in database.users.find({}, {"telegram_user_id": 1}):
            try:
                await client.send_message(user["telegram_user_id"], announcement)
                delivered += 1
            except Exception:
                failed += 1
            await asyncio.sleep(0.04)
        await event.reply(f"Broadcast complete. Delivered: {delivered}; failed: {failed}.")

    @client.on(events.NewMessage(pattern=r"^/cancel(?:@\w+)?$", incoming=True))
    async def cancel_handler(event):
        admin_ids = settings.admin_ids or ((settings.admin_id,) if settings.admin_id else ())
        if event.is_private and event.sender_id in admin_ids and await application.state.cancel_login_flow(event.sender_id):
            await event.reply("Login cancelled.")
            return
        task = application.state.upload_tasks.get(event.sender_id)
        if task and not task.done():
            task.cancel()
            await event.reply("Upload cancelled.")
        else:
            await event.reply("No upload is currently running.")

    @client.on(events.NewMessage(incoming=True, func=lambda event: event.is_private and bool(event.message.media)))
    async def media_handler(event):
        user_id = event.sender_id
        if not application.state.mtproto_available:
            await event.reply("Please /login first to enable uploads.")
            return
        user_record = await database.users.find_one({"telegram_user_id": user_id})
        if user_record and user_record.get("banned"):
            await event.reply("Your account is currently restricted from uploading.")
            return
        if not user_can_upload(user_record, user_id, settings.admin_ids or settings.admin_id):
            await event.reply("This account is not authorized to upload. Ask the administrator for upload access.")
            return
        user_limit = user_record.get("max_upload_bytes") if user_record else None
        message_size = int(getattr(getattr(event.message, "document", None), "size", 0) or 0)
        if user_limit is not None and message_size > user_limit:
            await event.reply(f"This file exceeds your upload limit of {user_limit} bytes.")
            return
        if user_id in application.state.upload_tasks:
            await event.reply("An upload is already in progress. Use /cancel before starting another.")
            return
        status_message = await event.reply("Copying this Telegram media to storage...")

        application.state.upload_tasks[user_id] = asyncio.current_task()
        try:
            sender = await event.get_sender()
            await ensure_user(user_id, getattr(sender, "username", None))
            record = await application.state.storage.store_message(event.message, user_id)
            await database.files.update_one({"file_id": record["file_id"]}, {"$setOnInsert": record}, upsert=True)
            await database.upload_logs.insert_one({"file_id": record["file_id"], "owner_id": user_id, "created_at": datetime.now(timezone.utc), "status": "completed"})
            base_url = await public_base_url(database)
            playback_secret = derive_playback_secret(settings.api_hash, settings.bot_token)
            player_url = create_owner_permanent_url(
                record["file_id"], user_id, base_url, playback_secret, f"/watch/{record['file_id']}"
            )
            download_url = create_owner_permanent_url(
                record["file_id"], user_id, base_url, playback_secret,
                f"/api/v1/stream/{record['file_id']}", "download=1",
            )
            await status_message.edit(upload_confirmation(record, player_url, base_url, download_url, permanent=True))
        except asyncio.CancelledError:
            await status_message.edit("Upload cancelled. A partially completed Telegram upload, if any, was not added to your catalog.")
        except Exception as exc:
            logger.exception("Telegram upload failed", extra={"user_id": user_id})
            message = str(exc)[:300] if isinstance(exc, ValueError) else "Unexpected Telegram or database error. Try again later."
            await status_message.edit(f"Upload failed: {message}")
        finally:
            application.state.upload_tasks.pop(user_id, None)

    register_course_handlers(client, database, settings)
    register_topic_archive_handlers(client, settings, application)