import re
import time
import uuid
from datetime import datetime, timezone

from telethon import Button, TelegramClient, events

from app.config import DEFAULT_PUBLIC_BASE_URL, SIGNED_URL_TTL_SECONDS
from app.security import create_owner_playback_url, derive_playback_secret


def user_can_access(record: dict, user_id: int) -> bool:
    visibility = record.get("visibility", "public")
    allowed_user_ids = record.get("allowed_user_ids", [])
    if allowed_user_ids and user_id not in allowed_user_ids:
        return False
    if visibility == "public":
        return True
    return user_id in allowed_user_ids


def register_course_handlers(client: TelegramClient, database, settings) -> None:
    async def ensure_user(event):
        sender = await event.get_sender()
        await database.users.update_one(
            {"telegram_user_id": event.sender_id},
            {
                "$set": {"username": getattr(sender, "username", None), "last_seen_at": datetime.now(timezone.utc)},
                "$setOnInsert": {"created_at": datetime.now(timezone.utc)},
            },
            upsert=True,
        )
        return await database.users.find_one({"telegram_user_id": event.sender_id})

    async def is_banned(user_id: int) -> bool:
        user = await database.users.find_one({"telegram_user_id": user_id}, {"banned": 1})
        return bool(user and user.get("banned"))

    async def user_can_open_content(content: dict, user_id: int) -> bool:
        if not content.get("enabled", True) or (not content.get("is_free", True) and user_id not in content.get("allowed_user_ids", [])):
            return False
        chapter = await database.chapters.find_one({"chapter_id": content["chapter_id"], "visible": True})
        if not chapter or (not chapter.get("is_free", True) and user_id not in chapter.get("allowed_user_ids", [])):
            return False
        subject = await database.subjects.find_one({"subject_id": chapter["subject_id"], "visibility": "public"})
        if not subject:
            return False
        course = await database.courses.find_one({"course_id": subject["course_id"], "status": "published"})
        return bool(course and user_can_access(course, user_id))

    async def show_courses(event, page: int = 0, search: str = "", replace: bool = False):
        query = {"status": "published", "$or": [{"visibility": "public"}, {"allowed_user_ids": event.sender_id}]}
        if search:
            query["name"] = {"$regex": re.escape(search[:80]), "$options": "i"}
        records = await database.courses.find(query).sort("sort_order", 1).skip(page * 8).limit(9).to_list(9)
        rows = []
        visible_records = []
        for course in records:
            if user_can_access(course, event.sender_id):
                visible_records.append(course)
                rows.append([Button.inline(course["name"][:60], data=f"cms:c:{course['course_id']}".encode())])
        has_next = len(records) > 8
        visible_records = visible_records[:8]
        rows = rows[:8]
        if has_next:
            rows.append([Button.inline("Next page", data=f"cms:p:{page + 1}".encode())])
        rows.append([Button.inline("Recently viewed", data=b"cms:recent"), Button.inline("Home", data=b"cms:home")])
        text = f"Courses ({page + 1})"
        if search:
            text += f"\nSearch: {search}"
        text += "\nChoose a course:" if visible_records else "\nNo published courses found."
        if replace:
            await event.edit(text, buttons=rows)
        else:
            await event.respond(text, buttons=rows)

    @client.on(events.NewMessage(pattern=r"^/courses(?:@\w+)?(?:\s+(.+))?$", incoming=True))
    async def courses_command(event):
        if event.is_private and not await is_banned(event.sender_id):
            await ensure_user(event)
            await show_courses(event, search=event.pattern_match.group(1) or "")
        elif event.is_private:
            await event.reply("Your account does not currently have course access.")

    @client.on(events.NewMessage(pattern=r"^/continue(?:@\w+)?$", incoming=True))
    async def continue_command(event):
        if not event.is_private or await is_banned(event.sender_id):
            return
        await ensure_user(event)
        cursor = database.user_progress.find({"user_id": event.sender_id, "completed": {"$ne": True}}).sort("last_viewed_at", -1).limit(8)
        rows = []
        async for progress in cursor:
            content = await database.contents.find_one({"content_id": progress["content_id"], "enabled": True})
            if content and await user_can_open_content(content, event.sender_id):
                rows.append([Button.inline(content["title"][:60], data=f"cms:i:{content['content_id']}".encode())])
        rows.append([Button.inline("Browse courses", data=b"cms:courses")])
        await event.respond("Continue watching" if len(rows) > 1 else "No recent course content.", buttons=rows)

    @client.on(events.CallbackQuery(data=re.compile(br"^cms:")))
    async def course_callback(event):
        user_id = event.sender_id
        if await is_banned(user_id):
            await event.answer("Your account does not currently have course access.", alert=True)
            return
        await ensure_user(event)
        parts = event.data.decode("utf-8").split(":")
        action = parts[1] if len(parts) > 1 else ""
        try:
            if action == "home":
                await event.edit("Course home", buttons=[[Button.inline("Browse courses", data=b"cms:courses"), Button.inline("Recently viewed", data=b"cms:recent")]])
                return
            if action == "courses":
                await show_courses(event, replace=True)
                return
            if action == "recent":
                cursor = database.user_progress.find({"user_id": user_id}).sort("last_viewed_at", -1).limit(8)
                rows = []
                async for progress in cursor:
                    content = await database.contents.find_one({"content_id": progress["content_id"], "enabled": True})
                    if content and await user_can_open_content(content, user_id):
                        rows.append([Button.inline(content["title"][:60], data=f"cms:i:{content['content_id']}".encode())])
                rows.append([Button.inline("Browse courses", data=b"cms:courses")])
                await event.edit("Recently viewed", buttons=rows)
                return
            if action == "p":
                await show_courses(event, page=max(0, int(parts[2])), replace=True)
                return
            if action == "c":
                course = await database.courses.find_one({"course_id": parts[2], "status": "published"})
                if not course or not user_can_access(course, user_id):
                    await event.answer("Course not available", alert=True)
                    return
                cursor = database.subjects.find({"course_id": course["course_id"], "visibility": "public"}).sort("sort_order", 1)
                rows = []
                async for subject in cursor:
                    rows.append([Button.inline(subject["name"][:60], data=f"cms:s:{subject['subject_id']}".encode())])
                rows.append([Button.inline("Back", data=b"cms:courses"), Button.inline("Home", data=b"cms:home")])
                await event.edit(course["name"], buttons=rows)
                return
            if action == "s":
                subject = await database.subjects.find_one({"subject_id": parts[2], "visibility": "public"})
                if not subject:
                    await event.answer("Subject not available", alert=True)
                    return
                course = await database.courses.find_one({"course_id": subject["course_id"], "status": "published"})
                if not course or not user_can_access(course, user_id):
                    await event.answer("Course not available", alert=True)
                    return
                cursor = database.chapters.find({"subject_id": subject["subject_id"], "visible": True}).sort("sort_order", 1)
                rows = []
                async for chapter in cursor:
                    if chapter.get("is_free", True) or user_id in chapter.get("allowed_user_ids", []):
                        rows.append([Button.inline(chapter["name"][:60], data=f"cms:h:{chapter['chapter_id']}".encode())])
                rows.append([Button.inline("Back", data=f"cms:c:{course['course_id']}".encode()), Button.inline("Home", data=b"cms:home")])
                await event.edit(subject["name"], buttons=rows)
                return
            if action == "h":
                chapter = await database.chapters.find_one({"chapter_id": parts[2], "visible": True})
                if not chapter or (not chapter.get("is_free", True) and user_id not in chapter.get("allowed_user_ids", [])):
                    await event.answer("Chapter not available", alert=True)
                    return
                subject = await database.subjects.find_one({"subject_id": chapter["subject_id"], "visibility": "public"})
                course = await database.courses.find_one({"course_id": subject["course_id"], "status": "published"}) if subject else None
                if not course or not user_can_access(course, user_id):
                    await event.answer("Chapter not available", alert=True)
                    return
                cursor = database.contents.find({"chapter_id": chapter["chapter_id"], "enabled": True}).sort("sort_order", 1)
                rows = []
                async for content in cursor:
                    if content.get("is_free", True) or user_id in content.get("allowed_user_ids", []):
                        rows.append([Button.inline(content["title"][:60], data=f"cms:i:{content['content_id']}".encode())])
                rows.extend([[Button.inline("Back", data=f"cms:s:{subject['subject_id']}".encode()), Button.inline("Home", data=b"cms:home")]])
                await event.edit(chapter["name"], buttons=rows)
                return
            if action == "i":
                content = await database.contents.find_one({"content_id": parts[2], "enabled": True})
                if not content or (not content.get("is_free", True) and user_id not in content.get("allowed_user_ids", [])):
                    await event.answer("Content not available", alert=True)
                    return
                chapter = await database.chapters.find_one({"chapter_id": content["chapter_id"], "visible": True})
                subject = await database.subjects.find_one({"subject_id": chapter["subject_id"], "visibility": "public"}) if chapter else None
                course = await database.courses.find_one({"course_id": subject["course_id"], "status": "published"}) if subject else None
                if not course or not user_can_access(course, user_id):
                    await event.answer("Content not available", alert=True)
                    return
                now = datetime.now(timezone.utc)
                await database.user_progress.update_one(
                    {"user_id": user_id, "content_id": content["content_id"]},
                    {"$set": {"last_viewed_at": now, "completed": False}, "$setOnInsert": {"created_at": now}},
                    upsert=True,
                )
                rows = []
                if content.get("external_url"):
                    rows.append([Button.url("Open lecture", content["external_url"])])
                elif content.get("file_id"):
                    stored_file = await database.files.find_one({"file_id": content["file_id"]})
                    if stored_file:
                        setting = await database.system_settings.find_one({"_id": "public_base_url"})
                        base_url = setting.get("value", DEFAULT_PUBLIC_BASE_URL) if setting else DEFAULT_PUBLIC_BASE_URL
                        if base_url == DEFAULT_PUBLIC_BASE_URL:
                            await event.edit("The administrator must set the public HTTPS URL before lectures can be opened.")
                            return
                        expires = int(time.time()) + SIGNED_URL_TTL_SECONDS
                        stream_url = create_owner_playback_url(
                            stored_file["file_id"], stored_file["owner_id"], base_url,
                            expires, derive_playback_secret(settings.api_hash, settings.bot_token),
                        )
                        rows.append([Button.url("Open content", stream_url)])
                rows.append([Button.inline("Mark complete", data=f"cms:done:{content['content_id']}".encode())])
                rows.append([Button.inline("Back to chapter", data=f"cms:h:{chapter['chapter_id']}".encode()), Button.inline("Home", data=b"cms:home")])
                await event.edit(content["title"], buttons=rows)
                return
            if action == "done":
                content_id = parts[2]
                content = await database.contents.find_one({"content_id": content_id})
                if not content or not await user_can_open_content(content, user_id):
                    await event.answer("Content not available", alert=True)
                    return
                await database.user_progress.update_one(
                    {"user_id": user_id, "content_id": content_id},
                    {"$set": {"completed": True, "completed_at": datetime.now(timezone.utc)}},
                    upsert=True,
                )
                await event.answer("Marked complete")
                return
            await event.answer("Unknown course action", alert=True)
        except Exception:
            await event.answer("Could not load this course item. Please try again.", alert=True)

    @client.on(events.NewMessage(pattern=r"^/course_new(?:@\w+)?\s+(.+)$", incoming=True))
    async def admin_course_new(event):
        if not event.is_private or event.sender_id != settings.admin_id:
            return
        name = event.pattern_match.group(1).strip()[:160]
        if not name:
            await event.reply("Usage: /course_new Course name")
            return
        now = datetime.now(timezone.utc)
        record = {
            "course_id": uuid.uuid4().hex,
            "name": name,
            "description": "",
            "category": "",
            "language": "English",
            "status": "draft",
            "visibility": "private",
            "sort_order": await database.courses.count_documents({}),
            "allowed_user_ids": [],
            "created_by": event.sender_id,
            "created_at": now,
            "updated_at": now,
        }
        await database.courses.insert_one(record)
        await event.reply(f"Draft course created. ID: {record['course_id']}")

    @client.on(events.NewMessage(pattern=r"^/course_publish(?:@\w+)?\s+([a-fA-F0-9]{32})$", incoming=True))
    async def admin_course_publish(event):
        if not event.is_private or event.sender_id != settings.admin_id:
            return
        course_id = event.pattern_match.group(1)
        result = await database.courses.update_one(
            {"course_id": course_id},
            {"$set": {"status": "published", "visibility": "public", "updated_at": datetime.now(timezone.utc)}},
        )
        await event.reply("Course published." if result.matched_count else "Course not found.")

    @client.on(events.NewMessage(pattern=r"^/subject_new(?:@\w+)?\s+([a-fA-F0-9]{32})\s+(.+)$", incoming=True))
    async def admin_subject_new(event):
        if not event.is_private or event.sender_id != settings.admin_id:
            return
        course_id, name = event.pattern_match.groups()
        if not await database.courses.find_one({"course_id": course_id}):
            await event.reply("Course not found.")
            return
        now = datetime.now(timezone.utc)
        record = {
            "subject_id": uuid.uuid4().hex,
            "course_id": course_id,
            "name": name.strip()[:160],
            "description": "",
            "visibility": "public",
            "sort_order": await database.subjects.count_documents({"course_id": course_id}),
            "created_by": event.sender_id,
            "created_at": now,
            "updated_at": now,
        }
        await database.subjects.insert_one(record)
        await event.reply(f"Subject created. ID: {record['subject_id']}")

    @client.on(events.NewMessage(pattern=r"^/chapter_new(?:@\w+)?\s+([a-fA-F0-9]{32})\s+(.+)$", incoming=True))
    async def admin_chapter_new(event):
        if not event.is_private or event.sender_id != settings.admin_id:
            return
        subject_id, name = event.pattern_match.groups()
        if not await database.subjects.find_one({"subject_id": subject_id}):
            await event.reply("Subject not found.")
            return
        now = datetime.now(timezone.utc)
        record = {
            "chapter_id": uuid.uuid4().hex,
            "subject_id": subject_id,
            "name": name.strip()[:160],
            "description": "",
            "sort_order": await database.chapters.count_documents({"subject_id": subject_id}),
            "visible": True,
            "is_free": True,
            "allowed_user_ids": [],
            "created_by": event.sender_id,
            "created_at": now,
            "updated_at": now,
        }
        await database.chapters.insert_one(record)
        await event.reply(f"Chapter created. ID: {record['chapter_id']}")

    @client.on(events.NewMessage(pattern=r"^/content_new(?:@\w+)?\s+([a-fA-F0-9]{32})\s+([a-fA-F0-9]{32})\s+(.+)$", incoming=True))
    async def admin_content_new(event):
        if not event.is_private or event.sender_id != settings.admin_id:
            return
        chapter_id, file_id, title = event.pattern_match.groups()
        if not await database.chapters.find_one({"chapter_id": chapter_id}):
            await event.reply("Chapter not found.")
            return
        file_record = await database.files.find_one({"file_id": file_id})
        if not file_record:
            await event.reply("Telegram file not found. Upload it first or use the existing file ID.")
            return
        mime_type = file_record.get("mime_type", "application/octet-stream")
        if mime_type.startswith("video/"):
            kind = "video"
        elif mime_type.startswith("audio/"):
            kind = "audio"
        elif mime_type == "application/pdf":
            kind = "pdf"
        elif mime_type in {"application/zip", "application/x-zip-compressed"}:
            kind = "zip"
        else:
            kind = "document"
        now = datetime.now(timezone.utc)
        record = {
            "content_id": uuid.uuid4().hex,
            "chapter_id": chapter_id,
            "title": title.strip()[:200],
            "description": "",
            "kind": kind,
            "file_id": file_id,
            "sort_order": await database.contents.count_documents({"chapter_id": chapter_id}),
            "is_free": True,
            "enabled": True,
            "allowed_user_ids": [],
            "created_by": event.sender_id,
            "created_at": now,
            "updated_at": now,
        }
        await database.contents.insert_one(record)
        await event.reply(f"Content linked without copying the Telegram file. ID: {record['content_id']}")
