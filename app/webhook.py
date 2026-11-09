import asyncio
import hmac
import logging
import re
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request
from pymongo.errors import DuplicateKeyError

from app.config import get_settings
from app.security import create_owner_permanent_url, derive_playback_secret, derive_webhook_secret

router = APIRouter()
logger = logging.getLogger("hr_stream.webhook")
settings = get_settings()


def _admin_ids() -> tuple[int, ...]:
    return settings.admin_ids or ((settings.admin_id,) if settings.admin_id else ())


async def _reply(request: Request, chat_id: int, text: str) -> None:
    await request.app.state.telegram_api.send_message(chat_id, text[:4000])


async def _broadcast(request: Request, text: str) -> None:
    cursor = request.app.state.database.users.find({}, {"telegram_user_id": 1})
    delivered = 0
    failed = 0
    async for user in cursor:
        try:
            await request.app.state.telegram_api.send_message(user["telegram_user_id"], text)
            delivered += 1
        except Exception:
            failed += 1
        await asyncio.sleep(0.04)
    logger.info("Webhook broadcast completed", extra={"delivered": delivered, "failed": failed})


async def _handle_message(request: Request, message: dict) -> None:
    sender = message.get("from") or {}
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    user_id = sender.get("id")
    if not chat_id or not user_id or chat.get("type") != "private":
        return

    database = request.app.state.database
    now = datetime.now(timezone.utc)
    await database.users.update_one(
        {"telegram_user_id": user_id},
        {
            "$set": {"username": sender.get("username"), "last_seen_at": now},
            "$setOnInsert": {"created_at": now},
        },
        upsert=True,
    )
    text = (message.get("text") or "").strip()
    command = text.split(maxsplit=1)[0].split("@", 1)[0] if text.startswith("/") else ""
    is_admin = user_id in _admin_ids()

    if command == "/start":
        await _reply(request, chat_id, "Welcome to Telegram cloud storage. Send a video, document, or audio file to store it, or use /help.")
        return
    if command == "/help":
        await _reply(request, chat_id, "Commands: /start, /help, /stats, /delete FILE_ID, /status. Owner: /broadcast MESSAGE.")
        return
    if command == "/status":
        session = "ready" if request.app.state.mtproto_available else "not configured"
        await _reply(request, chat_id, f"Service: online\nDeployment: webhook\nMTProto streaming session: {session}")
        return
    if command == "/stats":
        query = {} if is_admin else {"owner_id": user_id}
        count = await database.files.count_documents(query)
        aggregate = await database.files.aggregate([
            {"$match": query},
            {"$group": {"_id": None, "bytes": {"$sum": "$file_size"}}},
        ]).to_list(1)
        await _reply(request, chat_id, f"Files: {count}\nStored bytes: {aggregate[0]['bytes'] if aggregate else 0}")
        return
    if command == "/broadcast":
        if not is_admin:
            await _reply(request, chat_id, "This command is restricted to the owner.")
            return
        announcement = text.partition(" ")[2].strip()
        if not announcement:
            await _reply(request, chat_id, "Usage: /broadcast message")
            return
        task = asyncio.create_task(_broadcast(request, announcement))
        request.app.state.webhook_tasks.add(task)
        task.add_done_callback(request.app.state.webhook_tasks.discard)
        await _reply(request, chat_id, "Broadcast started.")
        return
    if command == "/delete":
        parts = text.split(maxsplit=1)
        if len(parts) != 2 or not re.fullmatch(r"[a-fA-F0-9]{32}", parts[1]):
            await _reply(request, chat_id, "Usage: /delete FILE_ID")
            return
        query = {"file_id": parts[1]}
        if not is_admin:
            query["owner_id"] = user_id
        record = await database.files.find_one(query)
        if not record:
            await _reply(request, chat_id, "File not found.")
            return
        user_client = request.app.state.user_client
        if user_client:
            await user_client.delete_messages(record["chat_id"], record["message_id"])
        else:
            await request.app.state.telegram_api.delete_message(record["chat_id"], record["message_id"])
        await database.files.delete_one({"file_id": record["file_id"]})
        request.app.state.metadata_cache.pop(record["file_id"])
        await _reply(request, chat_id, "File deleted.")
        return

    media_keys = ("video", "document", "audio", "photo")
    if not any(message.get(key) for key in media_keys):
        return
    user = await database.users.find_one({"telegram_user_id": user_id})
    if user and user.get("banned"):
        await _reply(request, chat_id, "Your account is currently restricted from uploading.")
        return
    if not is_admin and not (user and user.get("upload_authorized")):
        await _reply(request, chat_id, "This account is not authorized to upload. Ask the administrator for upload access.")
        return

    message_size = max(
        (int((message.get(key) or [{}])[-1 if key == "photo" else 0].get("file_size") or 0) for key in media_keys if message.get(key)),
        default=0,
    )
    user_limit = user.get("max_upload_bytes") if user else None
    if user_limit is not None and message_size > user_limit:
        await _reply(request, chat_id, f"This file exceeds your upload limit of {user_limit} bytes.")
        return

    try:
        async with request.app.state.webhook_upload_lock:
            record = await request.app.state.storage.store_webhook_message(
                message, user_id, request.app.state.telegram_api
            )
            try:
                await database.files.update_one({"file_id": record["file_id"]}, {"$setOnInsert": record}, upsert=True)
            except DuplicateKeyError:
                existing = await database.files.find_one({
                    "owner_id": user_id,
                    "source_file_unique_id": record.get("source_file_unique_id"),
                })
                if not existing:
                    raise
                await request.app.state.telegram_api.delete_message(record["chat_id"], record["message_id"])
                record = existing
        await database.upload_logs.insert_one({
            "file_id": record["file_id"],
            "owner_id": user_id,
            "created_at": datetime.now(timezone.utc),
            "status": "completed",
        })
        setting = await database.system_settings.find_one({"_id": "public_base_url"})
        base_url = setting.get("value", settings.base_url) if setting else settings.base_url
        playback_secret = derive_playback_secret(settings.api_hash, settings.bot_token)
        player_url = create_owner_permanent_url(
            record["file_id"], user_id, base_url, playback_secret, f"/watch/{record['file_id']}"
        )
        download_url = create_owner_permanent_url(
            record["file_id"], user_id, base_url, playback_secret,
            f"/api/v1/stream/{record['file_id']}", "download=1",
        )
        await _reply(
            request,
            chat_id,
            f"Stored: {record['filename']} ({record['file_size']} bytes)\n"
            f"File ID: {record['file_id']}\nPlayer URL (permanent): {player_url}\nDownload URL: {download_url}",
        )
    except ValueError as exc:
        await _reply(request, chat_id, str(exc))
    except Exception:
        logger.exception("Webhook upload failed", extra={"user_id": user_id})
        await _reply(request, chat_id, "Upload failed. Please try again later.")


@router.post("/telegram/webhook", include_in_schema=False)
async def telegram_webhook(request: Request):
    provided = request.headers.get("x-telegram-bot-api-secret-token", "")
    if not hmac.compare_digest(provided, derive_webhook_secret(settings.bot_token)):
        raise HTTPException(status_code=401, detail="Invalid webhook secret")
    try:
        update = await request.json()
        update_id = int(update["update_id"])
    except (ValueError, KeyError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid Telegram update") from None

    database = request.app.state.database
    try:
        await database.webhook_updates.insert_one({
            "update_id": update_id,
            "status": "processing",
            "created_at": datetime.now(timezone.utc),
        })
    except DuplicateKeyError:
        previous = await database.webhook_updates.find_one({"update_id": update_id})
        if previous and previous.get("status") == "completed":
            return {"ok": True}
        if previous and previous.get("status") == "processing":
            created_at = previous.get("created_at")
            if created_at and (datetime.now(timezone.utc) - created_at).total_seconds() < 300:
                raise HTTPException(status_code=503, detail="Update is still being processed")
        await database.webhook_updates.update_one(
            {"update_id": update_id},
            {"$set": {"status": "processing", "created_at": datetime.now(timezone.utc)}},
        )

    try:
        if update.get("message"):
            await _handle_message(request, update["message"])
        await database.webhook_updates.update_one(
            {"update_id": update_id},
            {"$set": {"status": "completed", "completed_at": datetime.now(timezone.utc)}},
        )
    except Exception:
        await database.webhook_updates.update_one(
            {"update_id": update_id},
            {"$set": {"status": "failed", "failed_at": datetime.now(timezone.utc)}},
        )
        logger.exception("Telegram webhook update failed", extra={"update_id": update_id})
        raise HTTPException(status_code=500, detail="Could not process Telegram update") from None
    return {"ok": True}