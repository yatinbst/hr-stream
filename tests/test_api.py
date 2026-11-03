import asyncio
from datetime import datetime, timedelta, timezone

import httpx

from app.main import MetadataCache, SlidingLimiter, app
from app.security import hash_api_key


class FakeCollection:
    def __init__(self, records=None):
        self.records = records or []

    async def find_one(self, query):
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


class FakeStorage:
    async def iter_file(self, record, offset, length, chunk_size):
        yield b"0123456789"[offset : offset + length]


def configured_app(key_record):
    app.state.database = type("Database", (), {})()
    app.state.database.api_keys = FakeCollection([key_record])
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
    app.state.limiter = SlidingLimiter()
    app.state.metadata_cache = MetadataCache(15)
    app.state.stream_semaphore = asyncio.Semaphore(2)
    app.state.storage = FakeStorage()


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


def test_admin_dashboard_page_is_served():
    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/admin")
        assert response.status_code == 200
        assert "Storage dashboard" in response.text
        assert "Create scoped API key" in response.text

    asyncio.run(run())