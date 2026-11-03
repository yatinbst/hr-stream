ACTIVE_SESSION_ID = "active"


async def get_active_session(database) -> dict | None:
    return await database.sessions.find_one({"_id": ACTIVE_SESSION_ID})


async def save_active_session(database, session: dict) -> None:
    record = {**session, "_id": ACTIVE_SESSION_ID}
    await database.sessions.replace_one({"_id": ACTIVE_SESSION_ID}, record, upsert=True)


async def delete_active_session(database) -> bool:
    result = await database.sessions.delete_one({"_id": ACTIVE_SESSION_ID})
    return bool(result.deleted_count)