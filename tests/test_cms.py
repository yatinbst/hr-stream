import asyncio
import re
from datetime import datetime, timezone

import httpx

from app.admin_auth import require_admin
from app.course_bot import user_can_access
from app.main import app, settings
from app.security import derive_admin_token, hash_api_key


class MemoryCursor:
    def __init__(self, records):
        self.records = list(records)

    def sort(self, key, direction=1):
        if isinstance(key, list):
            for field, order in reversed(key):
                self.records.sort(key=lambda item: item.get(field, 0), reverse=order < 0)
        else:
            self.records.sort(key=lambda item: item.get(key, 0), reverse=direction < 0)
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
        self._position = 0
        return self

    async def __anext__(self):
        if self._position >= len(self.records):
            raise StopAsyncIteration
        value = self.records[self._position]
        self._position += 1
        return value


class MemoryCollection:
    def __init__(self, records=None):
        self.records = records or []

    def _matches(self, record, query):
        for field, expected in query.items():
            if field == "$or":
                if not any(self._matches(record, condition) for condition in expected):
                    return False
                continue
            actual = record.get(field)
            if isinstance(expected, dict):
                if "$ne" in expected and actual == expected["$ne"]:
                    return False
                if "$in" in expected and actual not in expected["$in"]:
                    return False
                if "$nin" in expected and actual in expected["$nin"]:
                    return False
                if "$exists" in expected and (field in record) != expected["$exists"]:
                    return False
                if "$regex" in expected:
                    flags = re.IGNORECASE if expected.get("$options") == "i" else 0
                    if not re.search(expected["$regex"], str(actual or ""), flags):
                        return False
            elif actual != expected:
                return False
        return True

    async def find_one(self, query, projection=None):
        for record in self.records:
            if self._matches(record, query):
                return dict(record)
        return None

    def find(self, query=None, projection=None):
        query = query or {}
        return MemoryCursor([dict(record) for record in self.records if self._matches(record, query)])

    async def count_documents(self, query):
        return sum(self._matches(record, query) for record in self.records)

    async def insert_one(self, record):
        self.records.append(dict(record))

    async def update_one(self, query, update, upsert=False):
        record = next((item for item in self.records if self._matches(item, query)), None)
        inserted = record is None
        if inserted and upsert:
            record = dict(query)
            self.records.append(record)
        if record is None:
            return type("Result", (), {"matched_count": 0, "modified_count": 0})()
        for key, value in update.get("$setOnInsert", {}).items():
            if inserted:
                record[key] = value
        record.update(update.get("$set", {}))
        for key, value in update.get("$inc", {}).items():
            record[key] = record.get(key, 0) + value
        for key in update.get("$unset", {}):
            record.pop(key, None)
        for key, value in update.get("$pull", {}).items():
            record[key] = [item for item in record.get(key, []) if item != value]
        return type("Result", (), {"matched_count": 0 if inserted else 1, "modified_count": 1})()

    async def delete_one(self, query):
        for index, record in enumerate(self.records):
            if self._matches(record, query):
                self.records.pop(index)
                return type("Result", (), {"deleted_count": 1})()
        return type("Result", (), {"deleted_count": 0})()

    async def delete_many(self, query):
        before = len(self.records)
        self.records[:] = [record for record in self.records if not self._matches(record, query)]
        return type("Result", (), {"deleted_count": before - len(self.records)})()


def configure_cms_app(admins=None):
    database = type("Database", (), {})()
    for name in (
        "admins", "activity_logs", "courses", "subjects", "chapters", "contents",
        "files", "users", "user_progress", "announcements", "usage_statistics",
    ):
        setattr(database, name, MemoryCollection((admins or []) if name == "admins" else []))
    app.state.database = database
    app.state.metadata_cache = type("Cache", (), {"pop": lambda self, key: None})()
    app.state.mtproto_available = True
    app.state.user_client = None
    return database


def super_headers():
    return {"X-Admin-Token": derive_admin_token(settings.bot_token, settings.admin_id)}


def test_course_visibility_is_bound_to_assigned_telegram_user_ids():
    assert user_can_access({"visibility": "public"}, 42)
    assert not user_can_access({"visibility": "private"}, 42)
    assert user_can_access({"visibility": "restricted", "allowed_user_ids": [42]}, 42)
    assert not user_can_access({"visibility": "restricted", "allowed_user_ids": [9]}, 42)
    assert not user_can_access({"visibility": "public", "allowed_user_ids": [9]}, 42)


def test_course_hierarchy_crud_preserves_telegram_file_on_default_delete():
    async def run():
        database = configure_cms_app()
        database.files.records.append({
            "file_id": "file-1", "owner_id": 55, "filename": "lecture.mp4",
            "file_size": 1024, "mime_type": "video/mp4", "chat_id": -100,
            "message_id": 7, "uploaded_at": datetime.now(timezone.utc),
        })
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            headers = super_headers()
            created_course = await client.post("/api/v1/cms/courses", headers=headers, json={
                "name": "CA Intermediate", "description": "Preparation", "status": "published", "visibility": "public",
            })
            course_id = created_course.json()["course"]["course_id"]
            created_subject = await client.post(f"/api/v1/cms/courses/{course_id}/subjects", headers=headers, json={"name": "Accounting"})
            subject_id = created_subject.json()["subject"]["subject_id"]
            created_chapter = await client.post(f"/api/v1/cms/subjects/{subject_id}/chapters", headers=headers, json={"name": "Standards"})
            chapter_id = created_chapter.json()["chapter"]["chapter_id"]
            created_content = await client.post(f"/api/v1/cms/chapters/{chapter_id}/contents", headers=headers, json={
                "title": "Lecture 01", "kind": "video", "file_id": "file-1", "is_free": True,
            })
            content_id = created_content.json()["content"]["content_id"]
            removed = await client.delete(f"/api/v1/cms/chapters/{chapter_id}", headers=headers)

        assert created_course.status_code == 200
        assert created_subject.status_code == 200
        assert created_chapter.status_code == 200
        assert created_content.status_code == 200
        assert removed.json()["deleted"] == chapter_id
        assert await database.contents.count_documents({"content_id": content_id}) == 0
        assert await database.files.count_documents({"file_id": "file-1"}) == 1

    asyncio.run(run())


def test_moderator_can_manage_courses_but_cannot_manage_admins():
    async def run():
        token = "hrs_admin_test_moderator_token"
        database = configure_cms_app([{
            "telegram_user_id": 234,
            "role": "moderator",
            "permissions": ["courses.manage"],
            "token_hash": hash_api_key(token),
            "active": True,
        }])
        headers = {"X-Admin-Token": token}
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            allowed = await client.post("/api/v1/cms/courses", headers=headers, json={"name": "Moderator course"})
            denied = await client.get("/api/v1/cms/admins", headers=headers)
        assert allowed.status_code == 200
        assert denied.status_code == 403
        assert await database.activity_logs.count_documents({"actor_id": 234}) == 2

    asyncio.run(run())


def test_public_course_navigation_hides_restricted_and_premium_records():
    async def run():
        database = configure_cms_app()
        database.courses.records.extend([
            {"course_id": "public-1", "name": "Public", "status": "published", "visibility": "public"},
            {"course_id": "private-1", "name": "Private", "status": "published", "visibility": "private"},
            {"course_id": "restricted-1", "name": "Restricted", "status": "published", "visibility": "public", "allowed_user_ids": [42]},
        ])
        database.subjects.records.append({"subject_id": "subject-1", "course_id": "public-1", "name": "Subject", "visibility": "public"})
        database.chapters.records.extend([
            {"chapter_id": "free-1", "subject_id": "subject-1", "name": "Free", "visible": True, "is_free": True},
            {"chapter_id": "paid-1", "subject_id": "subject-1", "name": "Paid", "visible": True, "is_free": False},
        ])
        database.contents.records.extend([
            {"content_id": "content-free", "chapter_id": "free-1", "title": "Free lesson", "enabled": True, "is_free": True, "file_id": "file-1"},
            {"content_id": "content-paid", "chapter_id": "free-1", "title": "Paid lesson", "enabled": True, "is_free": False, "file_id": "file-1"},
        ])
        database.files.records.append({"file_id": "file-1", "owner_id": 42, "filename": "lesson.mp4", "file_size": 12, "mime_type": "video/mp4"})
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            courses = await client.get("/api/v1/courses")
            chapters = await client.get("/api/v1/subjects/subject-1/chapters")
            contents = await client.get("/api/v1/chapters/free-1/contents")

        assert [course["course_id"] for course in courses.json()["courses"]] == ["public-1"]
        assert [chapter["chapter_id"] for chapter in chapters.json()["chapters"]] == ["free-1"]
        assert [content["content_id"] for content in contents.json()["contents"]] == ["content-free"]
        assert "stream_url" in contents.json()["contents"][0]

    asyncio.run(run())


def test_super_admin_can_create_and_revoke_moderator_without_plaintext_storage():
    async def run():
        database = configure_cms_app()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            created = await client.post("/api/v1/cms/admins", headers=super_headers(), json={"telegram_user_id": 234, "role": "moderator"})
            listed = await client.get("/api/v1/cms/admins", headers=super_headers())
            token = created.json()["token"]
            assert hash_api_key(token) == database.admins.records[0]["token_hash"]
            assert token not in str(listed.json())
            removed = await client.delete("/api/v1/cms/admins/234", headers=super_headers())
            cannot_remove_primary = await client.delete(f"/api/v1/cms/admins/{settings.admin_id}", headers=super_headers())

        assert created.status_code == 200
        assert removed.status_code == 200
        assert cannot_remove_primary.status_code == 403
        assert database.admins.records[0]["active"] is False
        assert "token_hash" not in database.admins.records[0]

    asyncio.run(run())
