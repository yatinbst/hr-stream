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
            if field == "$and":
                if not all(self._matches(record, condition) for condition in expected):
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
            public_courses = await client.get("/api/v1/courses")
            public_subjects = await client.get(f"/api/v1/courses/{course_id}/subjects")
            public_chapters = await client.get(f"/api/v1/subjects/{subject_id}/chapters")
            public_contents = await client.get(f"/api/v1/chapters/{chapter_id}/contents")
            removed = await client.delete(f"/api/v1/cms/chapters/{chapter_id}", headers=headers)

        assert created_course.status_code == 200
        assert created_subject.status_code == 200
        assert created_chapter.status_code == 200
        assert created_content.status_code == 200
        assert [course["course_id"] for course in public_courses.json()["courses"]] == [course_id]
        assert [subject["subject_id"] for subject in public_subjects.json()["subjects"]] == [subject_id]
        assert [chapter["chapter_id"] for chapter in public_chapters.json()["chapters"]] == [chapter_id]
        assert [content["content_id"] for content in public_contents.json()["contents"]] == [content_id]
        assert public_contents.json()["contents"][0]["stream_url"]
        assert removed.json()["deleted"] == chapter_id
        assert await database.contents.count_documents({"content_id": content_id}) == 0
        assert await database.files.count_documents({"file_id": "file-1"}) == 1

    asyncio.run(run())


def test_course_hierarchy_fields_status_validation_reorder_and_delete():
    async def run():
        database = configure_cms_app()
        database.files.records.append({
            "file_id": "thumbnail-1", "owner_id": 42, "filename": "thumbnail.jpg",
            "file_size": 100, "mime_type": "image/jpeg",
        })
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            headers = super_headers()
            invalid_course = await client.post(
                "/api/v1/cms/courses",
                headers=headers,
                json={"name": "Invalid course", "allowed_user_ids": [0]},
            )
            course_response = await client.post("/api/v1/cms/courses", headers=headers, json={
                "name": "CA Intermediate September 2027",
                "short_name": "CA Inter",
                "attempt": "September 2027",
                "status": "published",
                "visibility": "public",
                "display_order": 3,
                "thumbnail_file_id": "thumbnail-1",
            })
            course = course_response.json()["course"]
            course_id = course["course_id"]
            duplicate_course = await client.post(
                "/api/v1/cms/courses", headers=headers, json={"name": " ca intermediate september 2027 "},
            )
            other_course = await client.post("/api/v1/cms/courses", headers=headers, json={"name": "CA Final"})
            other_course_id = other_course.json()["course"]["course_id"]

            first_subject = await client.post(
                f"/api/v1/cms/courses/{course_id}/subjects",
                headers=headers,
                json={"name": "Taxation", "subject_code": "TX", "status": "active", "display_order": 2},
            )
            subject_id = first_subject.json()["subject"]["subject_id"]
            matching_courses = await client.get(
                "/api/v1/cms/courses?q=September&status=published&limit=1&offset=0",
                headers=headers,
            )
            same_subject_other_course = await client.post(
                f"/api/v1/cms/courses/{other_course_id}/subjects",
                headers=headers,
                json={"name": "Taxation"},
            )
            duplicate_subject = await client.post(
                f"/api/v1/cms/courses/{course_id}/subjects",
                headers=headers,
                json={"name": " taxation "},
            )
            duplicate_subject_code = await client.post(
                f"/api/v1/cms/courses/{course_id}/subjects",
                headers=headers,
                json={"name": "Taxation Advanced", "subject_code": "tx"},
            )
            first_chapter = await client.post(
                f"/api/v1/cms/subjects/{subject_id}/chapters",
                headers=headers,
                json={"chapter_number": "1", "name": "Introduction"},
            )
            chapter_id = first_chapter.json()["chapter"]["chapter_id"]
            second_chapter = await client.post(
                f"/api/v1/cms/subjects/{subject_id}/chapters",
                headers=headers,
                json={"chapter_number": "2", "name": "Income tax"},
            )
            second_chapter_id = second_chapter.json()["chapter"]["chapter_id"]
            matching_subjects = await client.get(
                f"/api/v1/cms/courses/{course_id}/subjects?q=TX&status=active",
                headers=headers,
            )
            duplicate_number = await client.post(
                f"/api/v1/cms/subjects/{subject_id}/chapters",
                headers=headers,
                json={"chapter_number": "1", "name": "Another chapter"},
            )
            reordered = await client.put(
                f"/api/v1/cms/subjects/{subject_id}/chapters/reorder",
                headers=headers,
                json={"ids": [second_chapter_id, chapter_id]},
            )
            edited = await client.patch(
                f"/api/v1/cms/chapters/{chapter_id}",
                headers=headers,
                json={"name": "Foundations", "chapter_number": "1A", "display_order": 1},
            )
            disabled_chapter = await client.patch(
                f"/api/v1/cms/chapters/{chapter_id}",
                headers=headers,
                json={"status": "disabled"},
            )
            public_while_chapter_disabled = await client.get(f"/api/v1/subjects/{subject_id}/chapters")
            reenabled_chapter = await client.patch(
                f"/api/v1/cms/chapters/{chapter_id}",
                headers=headers,
                json={"status": "active"},
            )
            archived_subject = await client.patch(
                f"/api/v1/cms/subjects/{subject_id}",
                headers=headers,
                json={"status": "archived"},
            )
            public_subjects = await client.get(f"/api/v1/courses/{course_id}/subjects")
            restored_subject = await client.patch(
                f"/api/v1/cms/subjects/{subject_id}",
                headers=headers,
                json={"status": "active"},
            )
            updated_course = await client.patch(
                f"/api/v1/cms/courses/{course_id}",
                headers=headers,
                json={"name": "CA Intermediate Sep 2027", "display_order": 4, "thumbnail_file_id": None},
            )
            disabled_course = await client.patch(
                f"/api/v1/cms/courses/{course_id}",
                headers=headers,
                json={"status": "disabled"},
            )
            public_while_disabled = await client.get("/api/v1/courses")
            reenabled_course = await client.patch(
                f"/api/v1/cms/courses/{course_id}",
                headers=headers,
                json={"status": "published"},
            )
            hierarchy = await client.get(f"/api/v1/cms/courses/{course_id}", headers=headers)
            delete_course = await client.delete(f"/api/v1/cms/courses/{course_id}", headers=headers)

        assert invalid_course.status_code == 422
        assert course_response.status_code == 200
        assert course["short_name"] == "CA Inter"
        assert course["attempt"] == "September 2027"
        assert course["display_order"] == 3
        assert duplicate_course.status_code == 409
        assert matching_courses.json()["total"] == 1
        assert matching_courses.json()["courses"][0]["subject_count"] == 1
        assert same_subject_other_course.status_code == 200
        assert duplicate_subject.status_code == 409
        assert duplicate_subject_code.status_code == 409
        assert matching_subjects.json()["total"] == 1
        assert matching_subjects.json()["subjects"][0]["chapter_count"] == 2
        assert duplicate_number.status_code == 409
        assert reordered.status_code == 200
        assert reordered.json()["ordered_ids"] == [second_chapter_id, chapter_id]
        assert edited.json()["chapter"]["name"] == "Foundations"
        assert edited.json()["chapter"]["chapter_number"] == "1A"
        assert edited.json()["chapter"]["sort_order"] == 1
        assert disabled_chapter.json()["chapter"]["status"] == "disabled"
        assert all(item["chapter_id"] != chapter_id for item in public_while_chapter_disabled.json()["chapters"])
        assert reenabled_chapter.json()["chapter"]["status"] == "active"
        assert archived_subject.json()["subject"]["status"] == "archived"
        assert public_subjects.json()["subjects"] == []
        assert restored_subject.json()["subject"]["status"] == "active"
        assert updated_course.json()["course"]["name"] == "CA Intermediate Sep 2027"
        assert updated_course.json()["course"]["thumbnail_file_id"] is None
        assert disabled_course.json()["course"]["status"] == "disabled"
        assert public_while_disabled.json()["courses"] == []
        assert reenabled_course.json()["course"]["status"] == "published"
        assert hierarchy.json()["course"]["subject_count"] == 1
        assert hierarchy.json()["course"]["chapter_count"] == 2
        assert delete_course.json()["deleted"] == course_id
        assert await database.subjects.count_documents({"subject_id": subject_id}) == 0
        assert await database.subjects.count_documents({"course_id": other_course_id}) == 1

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
