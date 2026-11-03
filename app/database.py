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
    await database.files.create_index([("owner_id", 1), ("uploaded_at", -1)])
    await database.files.create_index([("filename", "text"), ("mime_type", "text")])
    await database.files.create_index([("owner_id", 1), ("file_size", 1), ("filename", 1)])
    await database.api_keys.create_index("key_hash", unique=True)
    await database.api_keys.create_index("key_id", unique=True)
    await database.streaming_sessions.create_index("session_id", unique=True)
    await database.streaming_sessions.create_index("expires_at", expireAfterSeconds=0)
    await database.upload_logs.create_index([("created_at", -1)])
    await database.usage_statistics.create_index([("date", 1), ("kind", 1)])
    await database.admins.create_index("telegram_user_id", unique=True)
