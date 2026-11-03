import re
import uuid
from datetime import datetime, timezone
from typing import Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from app.admin_auth import ROLE_PERMISSIONS, require_admin
from app.config import SIGNED_URL_TTL_SECONDS, get_settings
from app.security import create_owner_playback_url, derive_playback_secret, generate_api_key, hash_api_key

admin_router = APIRouter(prefix="/api/v1/cms", tags=["course management"])
public_router = APIRouter(prefix="/api/v1", tags=["public courses"])


class CourseInput(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=160)
    description: str | None = Field(default=None, max_length=5000)
    category: str | None = Field(default=None, max_length=100)
    language: str | None = Field(default=None, max_length=40)
    status: Literal["draft", "published", "archived"] | None = None
    visibility: Literal["public", "private", "restricted", "premium"] | None = None
    sort_order: int | None = None
    allowed_user_ids: list[int] | None = None
    thumbnail_file_id: str | None = None


class SubjectInput(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=160)
    description: str | None = Field(default=None, max_length=5000)
    visibility: Literal["public", "private", "restricted"] | None = None
    sort_order: int | None = None
    thumbnail_file_id: str | None = None
    announcement: str | None = Field(default=None, max_length=2000)


class ChapterInput(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=160)
    description: str | None = Field(default=None, max_length=5000)
    sort_order: int | None = None
    visible: bool | None = None
    is_free: bool | None = None
    allowed_user_ids: list[int] | None = None
    thumbnail_file_id: str | None = None


class ContentInput(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=5000)
    kind: Literal["video", "pdf", "document", "audio", "zip", "external_video"] | None = None
    file_id: str | None = None
    external_url: str | None = None
    sort_order: int | None = None
    is_free: bool | None = None
    enabled: bool | None = None
    allowed_user_ids: list[int] | None = None


class ReorderInput(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=500)


class AdminCreateInput(BaseModel):
    telegram_user_id: int = Field(gt=0)
    role: Literal["moderator"] = "moderator"


class UserPatchInput(BaseModel):
    banned: bool | None = None
    api_access: bool | None = None
    upload_authorized: bool | None = None
    max_upload_bytes: int | None = Field(default=None, ge=0)


class AnnouncementInput(BaseModel):
    title: str = Field(min_length=1, max_length=160)
    body: str = Field(min_length=1, max_length=5000)
    course_id: str | None = None
    published: bool = True


def _document(record: dict) -> dict:
    record.pop("_id", None)
    return record


def _public_file(record: dict) -> dict:
    uploaded_at = record.get("uploaded_at")
    return {
        "file_id": record["file_id"],
        "filename": record["filename"],
        "file_size": record["file_size"],
        "mime_type": record["mime_type"],
        "uploaded_at": uploaded_at.isoformat() if uploaded_at else None,
    }


async def _find_file(database, file_id: str | None) -> dict | None:
    if not file_id:
        return None
    record = await database.files.find_one({"file_id": file_id})
    if not record:
        raise HTTPException(status_code=404, detail=f"Telegram file {file_id} not found")
    return record


async def _check_thumbnail(database, values: dict) -> None:
    if values.get("thumbnail_file_id"):
        await _find_file(database, values["thumbnail_file_id"])


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _get_hierarchy(database, course_id: str) -> tuple[dict, list[dict], list[dict], list[dict]]:
    course = await database.courses.find_one({"course_id": course_id})
    if not course:
        raise HTTPException(status_code=404, detail="Course not found")
    subjects = await database.subjects.find({"course_id": course_id}).sort("sort_order", 1).to_list(1000)
    subject_ids = [item["subject_id"] for item in subjects]
    chapters = await database.chapters.find({"subject_id": {"$in": subject_ids}}).sort("sort_order", 1).to_list(5000) if subject_ids else []
    chapter_ids = [item["chapter_id"] for item in chapters]
    contents = await database.contents.find({"chapter_id": {"$in": chapter_ids}}).sort("sort_order", 1).to_list(10000) if chapter_ids else []
    return course, subjects, chapters, contents


async def _remove_tree(request: Request, contents: list[dict], delete_stored_files: bool) -> list[str]:
    database = request.app.state.database
    content_ids = [item["content_id"] for item in contents]
    candidate_file_ids = sorted({item["file_id"] for item in contents if item.get("file_id")})
    deleted_file_ids = []
    if delete_stored_files and candidate_file_ids:
        if not request.app.state.mtproto_available:
            raise HTTPException(status_code=503, detail="MTProto is logged out; files cannot be deleted")
        for file_id in candidate_file_ids:
            other_references = await database.contents.count_documents({
                "file_id": file_id,
                "content_id": {"$nin": content_ids},
            })
            if other_references:
                continue
            file_record = await database.files.find_one({"file_id": file_id})
            if not file_record:
                continue
            try:
                await request.app.state.user_client.delete_messages(file_record["chat_id"], file_record["message_id"])
            except Exception:
                raise HTTPException(status_code=502, detail=f"Telegram could not delete file {file_id}; hierarchy was preserved")
            await database.files.delete_one({"file_id": file_id})
            request.app.state.metadata_cache.pop(file_id)
            deleted_file_ids.append(file_id)
    if content_ids:
        await database.contents.delete_many({"content_id": {"$in": content_ids}})
        await database.user_progress.delete_many({"content_id": {"$in": content_ids}})
    return deleted_file_ids


async def _reorder(database, collection_name: str, parent_field: str, parent_id: str, ids: list[str], id_field: str):
    if len(set(ids)) != len(ids):
        raise HTTPException(status_code=422, detail="Order list contains duplicate IDs")
    collection = database[collection_name]
    records = await collection.find({parent_field: parent_id}, {id_field: 1}).to_list(5000)
    existing_ids = {record[id_field] for record in records}
    if set(ids) != existing_ids:
        raise HTTPException(status_code=422, detail="Order list must include every child exactly once")
    for position, item_id in enumerate(ids):
        await collection.update_one({id_field: item_id, parent_field: parent_id}, {"$set": {"sort_order": position, "updated_at": _now()}})
    return {"ordered_ids": ids}


@admin_router.get("/overview")
async def cms_overview(request: Request):
    await require_admin(request, "dashboard.view")
    database = request.app.state.database
    file_summary = await database.files.aggregate([{"$group": {"_id": None, "total": {"$sum": 1}, "bytes": {"$sum": "$file_size"}}}]).to_list(1)
    video_count = await database.contents.count_documents({"kind": "video"})
    document_count = await database.contents.count_documents({"kind": {"$in": ["pdf", "document", "zip"]}})
    return {
        "users": await database.users.count_documents({}),
        "active_users_30d": await database.users.count_documents({"last_seen_at": {"$gte": datetime.fromtimestamp(_now().timestamp() - 30 * 86400, timezone.utc)}}),
        "files": file_summary[0]["total"] if file_summary else 0,
        "telegram_storage_bytes": file_summary[0]["bytes"] if file_summary else 0,
        "videos": video_count,
        "documents": document_count,
        "courses": await database.courses.count_documents({}),
        "subjects": await database.subjects.count_documents({}),
        "chapters": await database.chapters.count_documents({}),
        "contents": await database.contents.count_documents({}),
        "stream_requests": sum(item.get("count", 0) for item in await database.usage_statistics.find({"kind": "api_request"}).to_list(10000)),
        "active_streams": await database.streaming_sessions.count_documents({"status": "active"}),
        "bandwidth_bytes": sum(item.get("bytes", 0) for item in await database.usage_statistics.find({"kind": "bandwidth"}).to_list(10000)),
        "recent_activity": [
            _document(item)
            for item in await database.activity_logs.find({}).sort("created_at", -1).limit(10).to_list(10)
        ],
    }


@admin_router.get("/courses")
async def list_courses(request: Request, q: str = "", include_archived: bool = True):
    await require_admin(request, "courses.view")
    query = {}
    if not include_archived:
        query["status"] = {"$ne": "archived"}
    if q.strip():
        query["name"] = {"$regex": re.escape(q.strip()[:100]), "$options": "i"}
    cursor = request.app.state.database.courses.find(query).sort([("sort_order", 1), ("created_at", -1)]).limit(500)
    return {"courses": [_document(record) async for record in cursor]}


@admin_router.get("/files")
async def list_cms_files(request: Request, limit: int = 500):
    await require_admin(request, "files.view")
    cursor = request.app.state.database.files.find({}).sort("uploaded_at", -1).limit(min(max(limit, 1), 1000))
    return {"files": [_public_file(record) async for record in cursor]}


@admin_router.post("/courses")
async def create_course(payload: CourseInput, request: Request):
    admin = await require_admin(request, "courses.manage")
    values = payload.model_dump(exclude_unset=True)
    if not values.get("name"):
        raise HTTPException(status_code=422, detail="Course name is required")
    await _check_thumbnail(request.app.state.database, values)
    now = _now()
    record = {
        "course_id": uuid.uuid4().hex,
        "name": values.get("name"),
        "description": values.get("description", ""),
        "category": values.get("category", ""),
        "language": values.get("language", "English"),
        "status": values.get("status", "draft"),
        "visibility": values.get("visibility", "private"),
        "sort_order": values.get("sort_order", 0),
        "allowed_user_ids": values.get("allowed_user_ids", []),
        "thumbnail_file_id": values.get("thumbnail_file_id"),
        "created_by": admin["telegram_user_id"],
        "created_at": now,
        "updated_at": now,
    }
    await request.app.state.database.courses.insert_one(record)
    return {"course": _document(record)}


@admin_router.get("/courses/{course_id}")
async def get_course(course_id: str, request: Request):
    await require_admin(request, "courses.view")
    course, subjects, chapters, contents = await _get_hierarchy(request.app.state.database, course_id)
    return {
        "course": _document(course),
        "subjects": [_document(item) for item in subjects],
        "chapters": [_document(item) for item in chapters],
        "contents": [_document(item) for item in contents],
    }


@admin_router.patch("/courses/{course_id}")
async def update_course(course_id: str, payload: CourseInput, request: Request):
    await require_admin(request, "courses.manage")
    database = request.app.state.database
    if not await database.courses.find_one({"course_id": course_id}):
        raise HTTPException(status_code=404, detail="Course not found")
    values = payload.model_dump(exclude_unset=True, exclude_none=True)
    await _check_thumbnail(database, values)
    if values:
        values["updated_at"] = _now()
        await database.courses.update_one({"course_id": course_id}, {"$set": values})
    return {"course": _document(await database.courses.find_one({"course_id": course_id}))}


@admin_router.delete("/courses/{course_id}")
async def delete_course(course_id: str, request: Request, delete_stored_files: bool = False):
    await require_admin(request, "courses.manage")
    database = request.app.state.database
    course, subjects, chapters, contents = await _get_hierarchy(database, course_id)
    deleted_files = await _remove_tree(request, contents, delete_stored_files)
    await database.chapters.delete_many({"chapter_id": {"$in": [item["chapter_id"] for item in chapters]}})
    await database.subjects.delete_many({"subject_id": {"$in": [item["subject_id"] for item in subjects]}})
    await database.announcements.delete_many({"course_id": course_id})
    await database.courses.delete_one({"course_id": course_id})
    return {"deleted": course_id, "deleted_file_ids": deleted_files}


@admin_router.put("/courses/reorder")
async def reorder_courses(payload: ReorderInput, request: Request):
    await require_admin(request, "courses.manage")
    database = request.app.state.database
    if len(set(payload.ids)) != len(payload.ids):
        raise HTTPException(status_code=422, detail="Order list contains duplicate IDs")
    records = await database.courses.find({}, {"course_id": 1}).to_list(5000)
    if set(payload.ids) != {item["course_id"] for item in records}:
        raise HTTPException(status_code=422, detail="Order list must include every course exactly once")
    for position, course_id in enumerate(payload.ids):
        await database.courses.update_one({"course_id": course_id}, {"$set": {"sort_order": position, "updated_at": _now()}})
    return {"ordered_ids": payload.ids}


@admin_router.post("/courses/{course_id}/subjects")
async def create_subject(course_id: str, payload: SubjectInput, request: Request):
    admin = await require_admin(request, "subjects.manage")
    database = request.app.state.database
    if not await database.courses.find_one({"course_id": course_id}):
        raise HTTPException(status_code=404, detail="Course not found")
    values = payload.model_dump(exclude_unset=True)
    if not values.get("name"):
        raise HTTPException(status_code=422, detail="Subject name is required")
    await _check_thumbnail(database, values)
    now = _now()
    record = {
        "subject_id": uuid.uuid4().hex,
        "course_id": course_id,
        "name": values["name"],
        "description": values.get("description", ""),
        "visibility": values.get("visibility", "public"),
        "sort_order": values.get("sort_order", await database.subjects.count_documents({"course_id": course_id})),
        "thumbnail_file_id": values.get("thumbnail_file_id"),
        "announcement": values.get("announcement", ""),
        "created_by": admin["telegram_user_id"],
        "created_at": now,
        "updated_at": now,
    }
    await database.subjects.insert_one(record)
    return {"subject": _document(record)}


@admin_router.get("/courses/{course_id}/subjects")
async def list_subjects(course_id: str, request: Request):
    await require_admin(request, "courses.view")
    if not await request.app.state.database.courses.find_one({"course_id": course_id}):
        raise HTTPException(status_code=404, detail="Course not found")
    cursor = request.app.state.database.subjects.find({"course_id": course_id}).sort("sort_order", 1)
    return {"subjects": [_document(record) async for record in cursor]}


@admin_router.patch("/subjects/{subject_id}")
async def update_subject(subject_id: str, payload: SubjectInput, request: Request):
    await require_admin(request, "subjects.manage")
    database = request.app.state.database
    record = await database.subjects.find_one({"subject_id": subject_id})
    if not record:
        raise HTTPException(status_code=404, detail="Subject not found")
    values = payload.model_dump(exclude_unset=True, exclude_none=True)
    await _check_thumbnail(database, values)
    if values:
        values["updated_at"] = _now()
        await database.subjects.update_one({"subject_id": subject_id}, {"$set": values})
    return {"subject": _document(await database.subjects.find_one({"subject_id": subject_id}))}


@admin_router.delete("/subjects/{subject_id}")
async def delete_subject(subject_id: str, request: Request, delete_stored_files: bool = False):
    await require_admin(request, "subjects.manage")
    database = request.app.state.database
    subject = await database.subjects.find_one({"subject_id": subject_id})
    if not subject:
        raise HTTPException(status_code=404, detail="Subject not found")
    chapters = await database.chapters.find({"subject_id": subject_id}).to_list(5000)
    chapter_ids = [item["chapter_id"] for item in chapters]
    contents = await database.contents.find({"chapter_id": {"$in": chapter_ids}}).to_list(10000) if chapter_ids else []
    deleted_files = await _remove_tree(request, contents, delete_stored_files)
    await database.chapters.delete_many({"subject_id": subject_id})
    await database.subjects.delete_one({"subject_id": subject_id})
    return {"deleted": subject_id, "deleted_file_ids": deleted_files}


@admin_router.put("/courses/{course_id}/subjects/reorder")
async def reorder_subjects(course_id: str, payload: ReorderInput, request: Request):
    await require_admin(request, "subjects.manage")
    return await _reorder(request.app.state.database, "subjects", "course_id", course_id, payload.ids, "subject_id")


@admin_router.post("/subjects/{subject_id}/chapters")
async def create_chapter(subject_id: str, payload: ChapterInput, request: Request):
    admin = await require_admin(request, "chapters.manage")
    database = request.app.state.database
    if not await database.subjects.find_one({"subject_id": subject_id}):
        raise HTTPException(status_code=404, detail="Subject not found")
    values = payload.model_dump(exclude_unset=True)
    if not values.get("name"):
        raise HTTPException(status_code=422, detail="Chapter name is required")
    await _check_thumbnail(database, values)
    now = _now()
    record = {
        "chapter_id": uuid.uuid4().hex,
        "subject_id": subject_id,
        "name": values["name"],
        "description": values.get("description", ""),
        "sort_order": values.get("sort_order", await database.chapters.count_documents({"subject_id": subject_id})),
        "visible": values.get("visible", True),
        "is_free": values.get("is_free", True),
        "allowed_user_ids": values.get("allowed_user_ids", []),
        "thumbnail_file_id": values.get("thumbnail_file_id"),
        "created_by": admin["telegram_user_id"],
        "created_at": now,
        "updated_at": now,
    }
    await database.chapters.insert_one(record)
    return {"chapter": _document(record)}


@admin_router.get("/subjects/{subject_id}/chapters")
async def list_chapters(subject_id: str, request: Request):
    await require_admin(request, "courses.view")
    cursor = request.app.state.database.chapters.find({"subject_id": subject_id}).sort("sort_order", 1)
    return {"chapters": [_document(record) async for record in cursor]}


@admin_router.patch("/chapters/{chapter_id}")
async def update_chapter(chapter_id: str, payload: ChapterInput, request: Request):
    await require_admin(request, "chapters.manage")
    database = request.app.state.database
    if not await database.chapters.find_one({"chapter_id": chapter_id}):
        raise HTTPException(status_code=404, detail="Chapter not found")
    values = payload.model_dump(exclude_unset=True, exclude_none=True)
    await _check_thumbnail(database, values)
    if values:
        values["updated_at"] = _now()
        await database.chapters.update_one({"chapter_id": chapter_id}, {"$set": values})
    return {"chapter": _document(await database.chapters.find_one({"chapter_id": chapter_id}))}


@admin_router.delete("/chapters/{chapter_id}")
async def delete_chapter(chapter_id: str, request: Request, delete_stored_files: bool = False):
    await require_admin(request, "chapters.manage")
    database = request.app.state.database
    if not await database.chapters.find_one({"chapter_id": chapter_id}):
        raise HTTPException(status_code=404, detail="Chapter not found")
    contents = await database.contents.find({"chapter_id": chapter_id}).to_list(10000)
    deleted_files = await _remove_tree(request, contents, delete_stored_files)
    await database.chapters.delete_one({"chapter_id": chapter_id})
    return {"deleted": chapter_id, "deleted_file_ids": deleted_files}


@admin_router.put("/subjects/{subject_id}/chapters/reorder")
async def reorder_chapters(subject_id: str, payload: ReorderInput, request: Request):
    await require_admin(request, "chapters.manage")
    return await _reorder(request.app.state.database, "chapters", "subject_id", subject_id, payload.ids, "chapter_id")


@admin_router.post("/chapters/{chapter_id}/contents")
async def create_content(chapter_id: str, payload: ContentInput, request: Request):
    admin = await require_admin(request, "contents.manage")
    database = request.app.state.database
    if not await database.chapters.find_one({"chapter_id": chapter_id}):
        raise HTTPException(status_code=404, detail="Chapter not found")
    values = payload.model_dump(exclude_unset=True)
    if not values.get("title") or not values.get("kind"):
        raise HTTPException(status_code=422, detail="Content title and kind are required")
    _validate_content_reference(values)
    if values.get("file_id"):
        await _find_file(database, values["file_id"])
    now = _now()
    record = {
        "content_id": uuid.uuid4().hex,
        "chapter_id": chapter_id,
        "title": values["title"],
        "description": values.get("description", ""),
        "kind": values["kind"],
        "file_id": values.get("file_id"),
        "external_url": values.get("external_url"),
        "sort_order": values.get("sort_order", await database.contents.count_documents({"chapter_id": chapter_id})),
        "is_free": values.get("is_free", True),
        "enabled": values.get("enabled", True),
        "allowed_user_ids": values.get("allowed_user_ids", []),
        "created_by": admin["telegram_user_id"],
        "created_at": now,
        "updated_at": now,
    }
    await database.contents.insert_one(record)
    return {"content": _document(record)}


def _validate_content_reference(values: dict) -> None:
    kind = values.get("kind")
    file_id = values.get("file_id")
    external_url = values.get("external_url")
    if kind == "external_video":
        if not external_url:
            raise HTTPException(status_code=422, detail="External video URL is required")
        parsed = urlsplit(external_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise HTTPException(status_code=422, detail="External video links must use HTTPS and cannot contain credentials")
    elif not file_id:
        raise HTTPException(status_code=422, detail="A Telegram file ID is required for this content type")


@admin_router.get("/chapters/{chapter_id}/contents")
async def list_contents(chapter_id: str, request: Request):
    await require_admin(request, "courses.view")
    cursor = request.app.state.database.contents.find({"chapter_id": chapter_id}).sort("sort_order", 1)
    return {"contents": [_document(record) async for record in cursor]}


@admin_router.patch("/contents/{content_id}")
async def update_content(content_id: str, payload: ContentInput, request: Request):
    await require_admin(request, "contents.manage")
    database = request.app.state.database
    current = await database.contents.find_one({"content_id": content_id})
    if not current:
        raise HTTPException(status_code=404, detail="Content not found")
    values = payload.model_dump(exclude_unset=True, exclude_none=True)
    merged = {**current, **values}
    _validate_content_reference(merged)
    if values.get("file_id"):
        await _find_file(database, values["file_id"])
    if values:
        values["updated_at"] = _now()
        await database.contents.update_one({"content_id": content_id}, {"$set": values})
    return {"content": _document(await database.contents.find_one({"content_id": content_id}))}


@admin_router.delete("/contents/{content_id}")
async def delete_content(content_id: str, request: Request):
    await require_admin(request, "contents.manage")
    database = request.app.state.database
    result = await database.contents.delete_one({"content_id": content_id})
    if not result.deleted_count:
        raise HTTPException(status_code=404, detail="Content not found")
    await database.user_progress.delete_many({"content_id": content_id})
    return {"deleted": content_id, "telegram_file_deleted": False}


@admin_router.put("/chapters/{chapter_id}/contents/reorder")
async def reorder_contents(chapter_id: str, payload: ReorderInput, request: Request):
    await require_admin(request, "contents.manage")
    return await _reorder(request.app.state.database, "contents", "chapter_id", chapter_id, payload.ids, "content_id")


@admin_router.get("/admins")
async def list_admins(request: Request):
    await require_admin(request, "admins.manage")
    cursor = request.app.state.database.admins.find({}, {"token_hash": 0}).sort("created_at", -1)
    records = [_document(record) async for record in cursor]
    return {"admins": records}


@admin_router.post("/admins")
async def create_admin(payload: AdminCreateInput, request: Request):
    actor = await require_admin(request, "admins.manage")
    database = request.app.state.database
    existing = await database.admins.find_one({"telegram_user_id": payload.telegram_user_id, "active": True})
    if existing:
        raise HTTPException(status_code=409, detail="This Telegram user is already an active administrator")
    token = "hrs_admin_" + generate_api_key().removeprefix("hrs_")
    record = {
        "telegram_user_id": payload.telegram_user_id,
        "role": payload.role,
        "permissions": sorted(ROLE_PERMISSIONS[payload.role]),
        "token_hash": hash_api_key(token),
        "active": True,
        "created_by": actor["telegram_user_id"],
        "created_at": _now(),
    }
    await database.admins.update_one({"telegram_user_id": payload.telegram_user_id}, {"$set": record}, upsert=True)
    return {"admin": {key: value for key, value in record.items() if key != "token_hash"}, "token": token}


@admin_router.delete("/admins/{telegram_user_id}")
async def remove_admin(telegram_user_id: int, request: Request):
    await require_admin(request, "admins.manage")
    if telegram_user_id == get_settings().admin_id:
        raise HTTPException(status_code=403, detail="The primary super administrator cannot be removed")
    result = await request.app.state.database.admins.update_one(
        {"telegram_user_id": telegram_user_id, "active": True},
        {"$set": {"active": False, "revoked_at": _now()}, "$unset": {"token_hash": ""}},
    )
    if not result.matched_count:
        raise HTTPException(status_code=404, detail="Active administrator not found")
    return {"removed": telegram_user_id}


@admin_router.get("/users")
async def search_users(request: Request, q: str = "", limit: int = 100):
    await require_admin(request, "users.view")
    query = {}
    term = q.strip()[:100]
    if term:
        if term.isdigit():
            query["telegram_user_id"] = int(term)
        else:
            query["username"] = {"$regex": re.escape(term.lstrip("@")), "$options": "i"}
    cursor = request.app.state.database.users.find(query, {"_id": 0}).sort("last_seen_at", -1).limit(min(max(limit, 1), 500))
    return {"users": [user async for user in cursor]}


@admin_router.get("/users/{telegram_user_id}")
async def user_detail(telegram_user_id: int, request: Request):
    await require_admin(request, "users.view")
    database = request.app.state.database
    user = await database.users.find_one({"telegram_user_id": telegram_user_id}, {"_id": 0})
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    files = await database.files.find({"owner_id": telegram_user_id}).sort("uploaded_at", -1).limit(100).to_list(100)
    progress = await database.user_progress.find({"user_id": telegram_user_id}).sort("last_viewed_at", -1).limit(100).to_list(100)
    keys = await database.api_keys.find({"owner_id": telegram_user_id}, {"key_id": 1}).to_list(500)
    key_ids = [item["key_id"] for item in keys] + [f"owner:{telegram_user_id}"]
    playback = await database.streaming_sessions.find({"key_id": {"$in": key_ids}}).sort("started_at", -1).limit(100).to_list(100)
    usage = await database.usage_statistics.find({"kind": "api_request", "key_id": {"$in": key_ids}}).to_list(10000)
    return {
        "user": user,
        "files": [_document(item) for item in files],
        "progress": [_document(item) for item in progress],
        "playback_history": [_document(item) for item in playback],
        "upload_count": await database.files.count_documents({"owner_id": telegram_user_id}),
        "api_requests": sum(item.get("count", 0) for item in usage),
        "bytes_uploaded": sum(item.get("file_size", 0) for item in files),
    }


@admin_router.patch("/users/{telegram_user_id}")
async def update_user(telegram_user_id: int, payload: UserPatchInput, request: Request):
    await require_admin(request, "users.manage")
    database = request.app.state.database
    values = payload.model_dump(exclude_unset=True)
    if not await database.users.find_one({"telegram_user_id": telegram_user_id}):
        raise HTTPException(status_code=404, detail="User not found")
    if values:
        values["updated_at"] = _now()
        await database.users.update_one({"telegram_user_id": telegram_user_id}, {"$set": values})
    return {"user": await database.users.find_one({"telegram_user_id": telegram_user_id}, {"_id": 0})}


@admin_router.post("/courses/{course_id}/announcements")
async def create_announcement(course_id: str, payload: AnnouncementInput, request: Request):
    admin = await require_admin(request, "courses.manage")
    database = request.app.state.database
    if not await database.courses.find_one({"course_id": course_id}):
        raise HTTPException(status_code=404, detail="Course not found")
    record = {
        "announcement_id": uuid.uuid4().hex,
        "course_id": course_id,
        "title": payload.title,
        "body": payload.body,
        "published": payload.published,
        "created_by": admin["telegram_user_id"],
        "created_at": _now(),
    }
    await database.announcements.insert_one(record)
    return {"announcement": record}


@admin_router.get("/activity")
async def list_activity(request: Request, limit: int = 100):
    await require_admin(request, "logs.view")
    cursor = request.app.state.database.activity_logs.find({}, {"_id": 0}).sort("created_at", -1).limit(min(max(limit, 1), 500))
    return {"activity": [item async for item in cursor]}


@public_router.get("/courses")
async def public_courses(request: Request, q: str = "", limit: int = 50, offset: int = 0):
    query = {
        "status": "published",
        "visibility": "public",
        "$or": [{"allowed_user_ids": {"$exists": False}}, {"allowed_user_ids": []}],
    }
    if q.strip():
        query["name"] = {"$regex": re.escape(q.strip()[:100]), "$options": "i"}
    cursor = request.app.state.database.courses.find(query).sort("sort_order", 1).skip(max(0, offset)).limit(min(max(limit, 1), 100))
    return {"courses": [_document(item) async for item in cursor]}


@public_router.get("/courses/{course_id}/subjects")
async def public_subjects(course_id: str, request: Request):
    course = await request.app.state.database.courses.find_one({"course_id": course_id, "status": "published", "visibility": "public"})
    if not course or course.get("allowed_user_ids"):
        raise HTTPException(status_code=404, detail="Course not found")
    cursor = request.app.state.database.subjects.find({"course_id": course_id, "visibility": "public"}).sort("sort_order", 1)
    return {"subjects": [_document(item) async for item in cursor]}


@public_router.get("/subjects/{subject_id}/chapters")
async def public_chapters(subject_id: str, request: Request):
    subject = await request.app.state.database.subjects.find_one({"subject_id": subject_id, "visibility": "public"})
    if not subject:
        raise HTTPException(status_code=404, detail="Subject not found")
    course = await request.app.state.database.courses.find_one({"course_id": subject["course_id"], "status": "published", "visibility": "public"})
    if not course or course.get("allowed_user_ids"):
        raise HTTPException(status_code=404, detail="Course not found")
    cursor = request.app.state.database.chapters.find({"subject_id": subject_id, "visible": True}).sort("sort_order", 1)
    chapters = [item async for item in cursor if item.get("is_free", True) and not item.get("allowed_user_ids")]
    return {"chapters": [_document(item) for item in chapters]}


@public_router.get("/chapters/{chapter_id}/contents")
async def public_contents(chapter_id: str, request: Request):
    database = request.app.state.database
    chapter = await database.chapters.find_one({"chapter_id": chapter_id, "visible": True, "is_free": True})
    if not chapter:
        raise HTTPException(status_code=404, detail="Chapter not found")
    subject = await database.subjects.find_one({"subject_id": chapter["subject_id"], "visibility": "public"})
    course = await database.courses.find_one({"course_id": subject.get("course_id") if subject else None, "status": "published", "visibility": "public"}) if subject else None
    if not course or course.get("allowed_user_ids"):
        raise HTTPException(status_code=404, detail="Chapter not found")
    cursor = database.contents.find({"chapter_id": chapter_id, "enabled": True}).sort("sort_order", 1)
    items = []
    async for content in cursor:
        if not content.get("is_free", True) or content.get("allowed_user_ids"):
            continue
        item = {key: value for key, value in content.items() if key not in {"_id", "allowed_user_ids"}}
        file_record = await _find_file(database, content.get("file_id")) if content.get("file_id") else None
        if file_record:
            expires = int(_now().timestamp()) + SIGNED_URL_TTL_SECONDS
            item["stream_url"] = create_owner_playback_url(
                file_record["file_id"], file_record["owner_id"], str(request.base_url), expires,
                derive_playback_secret(get_settings().api_hash, get_settings().bot_token),
            )
        items.append(item)
    return {"contents": items}
