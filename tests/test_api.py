import asyncio
import re
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from pymongo.errors import DuplicateKeyError

from app import webhook
from app.main import START_COMMAND_PATTERN, MetadataCache, SlidingLimiter, app, configure_bot_commands, settings, upload_confirmation, user_can_upload, validate_public_base_url
from app.security import create_owner_permanent_url, create_owner_playback_url, derive_admin_token, derive_playback_secret, derive_webhook_secret, hash_api_key


class FakeCollection:
    def __init__(self, records=None):
        self.records = records or []

    async def find_one(self, query, projection=None):
        for record in self.records:
            matched = True
            for name, value in query.items():
                if isinstance(value, dict) and "$ne" in value:
                    matched = matched and record.get(name) != value["$ne"]
                elif record.get(name) != value:
                    matched = False
            if matched:
                return record
        return None

    async def update_one(self, query, update, upsert=False):
        record = await self.find_one(query)
        if record is None and upsert:
            record = dict(query)
            self.records.append(record)
        if record:
            record.update(update.get("$set", {}))
            for key, value in update.get("$inc", {}).items():
                record[key] = record.get(key, 0) + value

    async def insert_one(self, record):
        self.records.append(record)

    def find(self, query=None, projection=None):
        return FakeCursor(self.records)

    async def count_documents(self, query):
        return sum(1 for _ in self.records)

    def aggregate(self, pipeline):
        return FakeCursor([])


class FakeCursor:
    def __init__(self, records):
        self.records = list(records)

    def sort(self, *args):
        return self

    def skip(self, amount):
        self.records = self.records[amount:]
        return self

    def limit(self, amount):
        self.records = self.records[:amount]
        return self

    async def to_list(self, length):
        return self.records[:length]

    def __aiter__(self):
        self.position = 0
        return self

    async def __anext__(self):
        if self.position >= len(self.records):
            raise StopAsyncIteration
        record = self.records[self.position]
        self.position += 1
        return record


class FakeStorage:
    async def iter_file(self, record, offset, length, chunk_size):
        yield b"0123456789"[offset : offset + length]


def configured_app(key_record):
    app.state.database = type("Database", (), {})()
    app.state.database.api_keys = FakeCollection([key_record])
    app.state.database.users = FakeCollection()
    app.state.database.files = FakeCollection([{
        "file_id": "file-1",
        "owner_id": 42,
        "filename": "clip.mp4",
        "file_size": 10,
        "mime_type": "video/mp4",
        "uploaded_at": datetime.now(timezone.utc),
        "chat_id": -100,
        "message_id": 1,
    }])
    app.state.database.usage_statistics = FakeCollection()
    app.state.database.streaming_sessions = FakeCollection()
    app.state.database.system_settings = FakeCollection()
    app.state.database.contents = FakeCollection()
    app.state.database.courses = FakeCollection()
    app.state.database.subjects = FakeCollection()
    app.state.database.chapters = FakeCollection()
    app.state.database.activity_logs = FakeCollection()
    app.state.database.upload_logs = FakeCollection()
    app.state.limiter = SlidingLimiter()
    app.state.metadata_cache = MetadataCache(15)
    app.state.stream_semaphore = asyncio.Semaphore(2)
    app.state.storage = FakeStorage()
    app.state.mtproto_available = True


def make_key(**overrides):
    record = {
        "_id": "key-record",
        "key_id": "key-1",
        "key_hash": hash_api_key("test-api-key"),
        "permissions": ["read", "stream"],
        "owner_id": 42,
        "allowed_file_ids": [],
        "allowed_domains": [],
        "request_limit_per_minute": 20,
        "request_count": 0,
        "revoked": False,
    }
    record.update(overrides)
    return record


def test_upload_access_is_explicit_and_never_grants_banned_users():
    assert user_can_upload({"upload_authorized": True}, 7, 42)
    assert not user_can_upload({"upload_authorized": False}, 7, 42)
    assert not user_can_upload(None, 7, 42)
    assert user_can_upload(None, 42, 42)
    assert not user_can_upload({"upload_authorized": True, "banned": True}, 7, 42)


def test_range_stream_returns_partial_content_and_headers():
    async def run():
        configured_app(make_key())
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get(
                "/api/v1/stream/file-1",
                headers={"X-API-Key": "test-api-key", "Range": "bytes=2-5"},
            )
        assert response.status_code == 206
        assert response.content == b"2345"
        assert response.headers["content-range"] == "bytes 2-5/10"
        assert response.headers["content-length"] == "4"
        assert response.headers["accept-ranges"] == "bytes"

    asyncio.run(run())


def test_expired_and_revoked_api_keys_are_rejected():
    async def request_with_key(key_record):
        configured_app(key_record)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get("/api/v1/info/file-1", headers={"X-API-Key": "test-api-key"})

    async def run():
        expired = await request_with_key(make_key(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
        revoked = await request_with_key(make_key(revoked=True))
        assert expired.status_code == 401
        assert revoked.status_code == 401

    asyncio.run(run())


def test_owner_signed_stream_url_works_and_is_owner_scoped():
    async def run():
        configured_app(make_key())
        expires = int(datetime.now(timezone.utc).timestamp()) + 60
        url = create_owner_playback_url(
            "file-1", 42, "http://test", expires, derive_playback_secret(settings.api_hash, settings.bot_token)
        )
        path, query = url.removeprefix("http://test").split("?", 1)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get(f"{path}?{query}", headers={"Range": "bytes=1-3"})
            other_owner_url = create_owner_playback_url(
                "file-1", 7, "http://test", expires, derive_playback_secret(settings.api_hash, settings.bot_token)
            )
            other_path, other_query = other_owner_url.removeprefix("http://test").split("?", 1)
            forbidden = await client.get(f"{other_path}?{other_query}")
        assert response.status_code == 206
        assert response.content == b"123"
        assert forbidden.status_code == 403

    asyncio.run(run())


def test_permanent_owner_player_and_download_links_are_signed_and_range_compatible():
    async def run():
        configured_app(make_key())
        secret = derive_playback_secret(settings.api_hash, settings.bot_token)
        player_url = create_owner_permanent_url("file-1", 42, "http://test", secret, "/watch/file-1")
        stream_url = create_owner_permanent_url(
            "file-1", 42, "http://test", secret, "/api/v1/stream/file-1"
        )
        download_url = create_owner_permanent_url(
            "file-1", 42, "http://test", secret, "/api/v1/stream/file-1", "download=1"
        )
        player_path, player_query = player_url.removeprefix("http://test").split("?", 1)
        stream_path, stream_query = stream_url.removeprefix("http://test").split("?", 1)
        download_path, download_query = download_url.removeprefix("http://test").split("?", 1)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            player = await client.get(f"{player_path}?{player_query}")
            streamed = await client.get(f"{stream_path}?{stream_query}", headers={"Range": "bytes=2-5"})
            downloaded = await client.get(f"{download_path}?{download_query}", headers={"Range": "bytes=2-5"})
        assert player.status_code == 200
        assert "<video controls" in player.text
        assert "/api/v1/stream/file-1?owner=42&amp;expires=0&amp;permanent=1" in player.text
        assert streamed.status_code == 206
        assert streamed.content == b"2345"
        assert downloaded.status_code == 206
        assert downloaded.headers["content-disposition"].startswith("attachment;")

    asyncio.run(run())


def test_banned_user_loses_api_key_and_signed_stream_access():
    async def run():
        configured_app(make_key())
        app.state.database.users = FakeCollection([{"telegram_user_id": 42, "banned": True}])
        expires = int(datetime.now(timezone.utc).timestamp()) + 60
        signed = create_owner_playback_url(
            "file-1", 42, "http://test", expires, derive_playback_secret(settings.api_hash, settings.bot_token)
        )
        path, query = signed.removeprefix("http://test").split("?", 1)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            api_key_response = await client.get("/api/v1/info/file-1", headers={"X-API-Key": "test-api-key"})
            signed_response = await client.get(f"{path}?{query}")
        assert api_key_response.status_code == 403
        assert signed_response.status_code == 403

    asyncio.run(run())


def test_public_base_url_requires_https_outside_localhost():
    assert validate_public_base_url("https://stream.example.com/") == "https://stream.example.com"
    assert validate_public_base_url("http://localhost:8000") == "http://localhost:8000"
    with pytest.raises(Exception):
        validate_public_base_url("http://stream.example.com")


def test_upload_confirmation_includes_signed_stream_url():
    stream_url = "https://stream.example.com/api/v1/stream/file-1?owner=42&expires=9999999999&sig=signature"
    record = {"filename": "lesson.mp4", "file_size": 10, "file_id": "file-1"}

    message = upload_confirmation(record, stream_url, "https://stream.example.com")

    assert stream_url in message
    assert "expires in 1 hour" in message
    assert "Set the deployed HTTPS origin" not in message


def test_admin_dashboard_page_is_served():
    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/admin")
        assert response.status_code == 200
        assert "Storage dashboard" in response.text
        assert "Create scoped API key" in response.text
        assert "Public playback URL" in response.text
        assert 'id="video-player"' in response.text
        assert 'id="playback-speed"' in response.text
        assert 'href="/admin/courses"' in response.text

    asyncio.run(run())


def test_course_manager_page_is_served():
    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/admin/courses")
        assert response.status_code == 200
        assert "Course manager" in response.text
        assert 'id="content-form"' in response.text
        assert 'id="subject-list"' in response.text

    asyncio.run(run())


def test_public_course_library_page_is_served():
    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/learn")
        assert response.status_code == 200
        assert "Browse courses" in response.text
        assert 'id="catalog"' in response.text
        assert 'id="video"' in response.text

    asyncio.run(run())


def test_root_redirects_to_admin_dashboard():
    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", follow_redirects=False) as client:
            response = await client.get("/")
        assert response.status_code == 307
        assert response.headers["location"] == "/admin"

    asyncio.run(run())


def test_start_command_matches_plain_mention_and_deep_link_payload():
    pattern = re.compile(START_COMMAND_PATTERN)
    assert pattern.match("/start")
    assert pattern.match("/start@hr_stream_bot")
    assert pattern.match("/start course_123")


def test_telegram_command_menu_is_registered():
    class FakeBot:
        async def __call__(self, request):
            self.request = request

    async def run():
        bot = FakeBot()
        await configure_bot_commands(bot)
        return bot.request

    request = asyncio.run(run())
    assert {command.command for command in request.commands} == {
        "start", "help", "upload", "mystorage", "search", "delete", "stats", "broadcast", "cancel",
        "courses", "continue", "update", "login", "logout", "status", "resend",
    }


def test_python_webhook_authenticates_and_deduplicates_updates(monkeypatch):
    class FakeWebhookUpdates:
        def __init__(self):
            self.records = []

        async def insert_one(self, record):
            if any(item["update_id"] == record["update_id"] for item in self.records):
                raise DuplicateKeyError("duplicate update")
            self.records.append(record)

        async def find_one(self, query):
            return next((item for item in self.records if item["update_id"] == query["update_id"]), None)

        async def update_one(self, query, update):
            record = await self.find_one(query)
            if record:
                record.update(update.get("$set", {}))

    class FakeTelegramAPI:
        def __init__(self):
            self.messages = []

        async def send_message(self, chat_id, text):
            self.messages.append((chat_id, text))

    async def run():
        configured_app(make_key())
        app.state.database.webhook_updates = FakeWebhookUpdates()
        app.state.telegram_api = FakeTelegramAPI()
        bot_token = "test-bot-token"
        monkeypatch.setattr(webhook, "settings", replace(webhook.settings, bot_token=bot_token))
        expected_secret = derive_webhook_secret(bot_token)
        update = {
            "update_id": 987,
            "message": {
                "from": {"id": 42, "username": "learner"},
                "chat": {"id": 42, "type": "private"},
                "text": "/start",
            },
        }
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            rejected = await client.post("/telegram/webhook", json=update, headers={
                "X-Telegram-Bot-Api-Secret-Token": "wrong-secret",
            })
            accepted = await client.post("/telegram/webhook", json=update, headers={
                "X-Telegram-Bot-Api-Secret-Token": expected_secret,
            })
            duplicate = await client.post("/telegram/webhook", json=update, headers={
                "X-Telegram-Bot-Api-Secret-Token": expected_secret,
            })
        assert rejected.status_code == 401
        assert accepted.status_code == 200
        assert duplicate.status_code == 200
        assert len(app.state.telegram_api.messages) == 1

    asyncio.run(run())


def test_admin_can_save_public_playback_origin():
    async def run():
        configured_app(make_key())
        headers = {"X-Admin-Token": derive_admin_token(settings.bot_token, settings.admin_id)}
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            saved = await client.put(
                "/api/v1/admin/settings",
                headers=headers,
                json={"public_base_url": "https://stream.example.com/"},
            )
            fetched = await client.get("/api/v1/admin/settings", headers=headers)
            rejected = await client.put(
                "/api/v1/admin/settings",
                headers=headers,
                json={"public_base_url": "http://stream.example.com"},
            )
        assert saved.status_code == 200
        assert saved.json()["public_base_url"] == "https://stream.example.com"
        assert fetched.json()["public_base_url"] == "https://stream.example.com"
        assert rejected.status_code == 422

    asyncio.run(run())


def test_admin_dashboard_includes_cms_overview_metrics():
    async def run():
        configured_app(make_key())
        headers = {"X-Admin-Token": derive_admin_token(settings.bot_token, settings.admin_id)}
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/api/v1/admin/dashboard", headers=headers)
        result = response.json()
        assert response.status_code == 200
        assert result["courses"] == 0
        assert result["subjects"] == 0
        assert result["chapters"] == 0
        assert result["videos"] == 0
        assert result["active_users_30d"] == 0
        assert result["recent_activity"] == []

    asyncio.run(run())


def test_admin_player_url_is_signed_and_requires_admin_token():
    async def run():
        configured_app(make_key())
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            denied = await client.post("/api/v1/admin/playback/file-1")
            issued = await client.post(
                "/api/v1/admin/playback/file-1",
                headers={"X-Admin-Token": derive_admin_token(settings.bot_token, settings.admin_id)},
            )
        assert denied.status_code == 401
        assert issued.status_code == 200
        assert "owner=42" in issued.json()["url"]
        assert issued.json()["mime_type"] == "video/mp4"

    asyncio.run(run())