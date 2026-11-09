from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorDatabase


async def connect_database(uri: str, database_name: str) -> tuple[AsyncIOMotorClient, AsyncIOMotorDatabase]:
    client = AsyncIOMotorClient(uri, serverSelectionTimeoutMS=5000, tz_aware=True)
    await client.admin.command("ping")
    database = client[database_name]
    await ensure_indexes(database)
    return client, database


async def ensure_indexes(database: AsyncIOMotorDatabase) -> None:
    await database.users.create_index("telegram_user_id", unique=True)
    await database.files.create_index("file_id", unique=True)
    await database.files.create_index(
        [("owner_id", 1), ("source_file_unique_id", 1)],
        unique=True,
        partialFilterExpression={"source_file_unique_id": {"$type": "string"}},
    )
    await database.files.create_index([("owner_id", 1), ("uploaded_at", -1)])
    await database.files.create_index([("filename", "text"), ("mime_type", "text")])
    await database.files.create_index([("owner_id", 1), ("file_size", 1), ("filename", 1)])
    await database.api_keys.create_index("key_hash", unique=True)
    await database.api_keys.create_index("key_id", unique=True)
    await database.streaming_sessions.create_index("session_id", unique=True)
    await database.streaming_sessions.create_index("expires_at", expireAfterSeconds=0)
    await database.upload_logs.create_index([("created_at", -1)])
    await database.webhook_updates.create_index("update_id", unique=True)
    await database.usage_statistics.create_index([("date", 1), ("kind", 1)])
    await database.admins.create_index("telegram_user_id", unique=True)
    await database.admins.create_index("token_hash", unique=True, sparse=True)
    await database.courses.create_index("course_id", unique=True)
    await database.courses.create_index([("status", 1), ("visibility", 1), ("sort_order", 1)])
    await database.subjects.create_index([("course_id", 1), ("status", 1), ("sort_order", 1)])
    await database.subjects.create_index("subject_id", unique=True)
    await database.subjects.create_index([("course_id", 1), ("sort_order", 1)])
    await database.chapters.create_index("chapter_id", unique=True)
    await database.chapters.create_index([("subject_id", 1), ("status", 1), ("sort_order", 1)])
    await database.chapters.create_index([("subject_id", 1), ("sort_order", 1)])
    await database.contents.create_index("content_id", unique=True)
    await database.contents.create_index([("chapter_id", 1), ("sort_order", 1)])
    await database.contents.create_index("file_id")
    await database.user_progress.create_index([("user_id", 1), ("content_id", 1)], unique=True)
    await database.user_progress.create_index([("user_id", 1), ("last_viewed_at", -1)])
    await database.watch_history.create_index([("user_id", 1), ("content_id", 1)], unique=True)
    await database.watch_history.create_index([("user_id", 1), ("watched_at", -1)])
    await database.login_tokens.create_index("token_hash", unique=True)
    await database.login_tokens.create_index("expires_at", expireAfterSeconds=0)
    await database.web_sessions.create_index("session_hash", unique=True)
    await database.web_sessions.create_index("expires_at", expireAfterSeconds=0)
    await database.announcements.create_index("announcement_id", unique=True)
    await database.announcements.create_index([("course_id", 1), ("created_at", -1)])
    await database.activity_logs.create_index([("created_at", -1)])
    await database.activity_logs.create_index([("actor_id", 1), ("created_at", -1)])
