import asyncio
import logging
import mimetypes
import uuid
from datetime import datetime, timezone
from pathlib import Path

from telethon import TelegramClient, errors

logger = logging.getLogger(__name__)


class TelegramStorage:
    def __init__(self, bot_client: TelegramClient, mtproto_client: TelegramClient, storage_channel: int, max_upload_bytes: int):
        self.bot_client = bot_client
        self.mtproto_client = mtproto_client
        self.storage_channel = storage_channel
        self.max_upload_bytes = max_upload_bytes

    async def store_message(self, message, owner_id: int) -> dict:
        media = message.media
        document = getattr(message, "document", None)
        photo = getattr(message, "photo", None)
        if not media or (not document and not photo):
            raise ValueError("Send a document, video, audio file, or photo to upload it.")

        attributes = getattr(document, "attributes", []) if document else []
        filename = next((item.file_name for item in attributes if getattr(item, "file_name", None)), None)
        filename = filename or f"telegram-{uuid.uuid4().hex}"
        size = int(getattr(document, "size", 0) or 0)
        if size > self.max_upload_bytes:
            raise ValueError(f"This file exceeds the configured upload limit of {self.max_upload_bytes} bytes.")
        mime_type = getattr(document, "mime_type", None) or ("image/jpeg" if photo else None)
        mime_type = mime_type or mimetypes.guess_type(filename)[0] or "application/octet-stream"
        filename = Path(filename).name
        if not Path(filename).suffix:
            filename += mimetypes.guess_extension(mime_type) or ""

        source_media = document or photo
        source_file_unique_id = str(getattr(source_media, "id", "")) or None
        existing = await self._find_duplicate(owner_id, source_file_unique_id)
        if existing:
            return existing

        attempts = 0
        source_message = message
        while True:
            try:
                stored = await self.bot_client.send_file(
                    self.storage_channel,
                    source_message.media,
                    caption=getattr(source_message, "message", None),
                    force_document=bool(document),
                    supports_streaming=mime_type.startswith("video/"),
                )
                break
            except errors.FloodWaitError as exc:
                attempts += 1
                if attempts > 3:
                    raise
                logger.warning("Telegram flood wait", extra={"wait_seconds": exc.seconds, "retry": attempts})
                await asyncio.sleep(exc.seconds + 1)
            except (errors.ServerError, errors.RpcCallFailError):
                attempts += 1
                if attempts > 3:
                    raise
                await asyncio.sleep(min(2**attempts, 15))
            except errors.RPCError as exc:
                if type(exc).__name__ != "FileReferenceExpiredError" or attempts >= 3:
                    raise
                refreshed_message = await self.bot_client.get_messages(message.peer_id, ids=message.id)
                if not refreshed_message or not refreshed_message.media:
                    raise
                source_message = refreshed_message
                attempts += 1

        stored_document = getattr(stored, "document", None)
        stored_photo = getattr(stored, "photo", None)
        stored_media = stored_document or stored_photo
        stored_size = int(getattr(stored_document, "size", 0) or size)
        metadata = {
            "attributes": [
                {
                    key: value
                    for key, value in vars(attribute).items()
                    if not key.startswith("_") and isinstance(value, (str, int, float, bool, type(None)))
                }
                for attribute in attributes
            ],
            "media_type": type(media).__name__,
        }
        record = {
            "file_id": uuid.uuid4().hex,
            "owner_id": owner_id,
            "chat_id": self.storage_channel,
            "message_id": stored.id,
            "telegram_file_id": str(getattr(stored_media, "id", "")),
            "file_unique_id": str(getattr(stored_media, "id", "")) or None,
            "source_chat_id": getattr(message, "chat_id", None),
            "source_message_id": getattr(message, "id", None),
            "source_file_unique_id": source_file_unique_id,
            "file_size": stored_size,
            "mime_type": mime_type,
            "filename": filename,
            "caption": getattr(message, "message", None),
            "metadata": metadata,
            "uploaded_at": datetime.now(timezone.utc),
        }
        logger.info("Stored Telegram media", extra={"file_id": record["file_id"], "size": stored_size})
        return record

    async def store_webhook_message(self, message: dict, owner_id: int, bot_api) -> dict:
        media_type = next((name for name in ("video", "document", "audio", "photo") if message.get(name)), None)
        if not media_type:
            raise ValueError("Send a video, document, or audio file to upload it.")
        source_media = message[media_type]
        if media_type == "photo":
            source_media = source_media[-1]
        size = int(source_media.get("file_size") or 0)
        if size > self.max_upload_bytes:
            raise ValueError(f"This file exceeds the configured upload limit of {self.max_upload_bytes} bytes.")
        mime_type = source_media.get("mime_type") or mimetypes.guess_type(source_media.get("file_name", ""))[0]
        mime_type = mime_type or ("video/mp4" if media_type == "video" else "application/octet-stream")
        filename = source_media.get("file_name") or f"telegram-{uuid.uuid4().hex}"
        filename = Path(filename).name
        if not Path(filename).suffix:
            filename += mimetypes.guess_extension(mime_type) or ""

        source_file_unique_id = source_media.get("file_unique_id")
        existing = await self._find_duplicate(owner_id, source_file_unique_id)
        if existing:
            return existing

        source_chat_id = message.get("chat", {}).get("id")
        source_message_id = message.get("message_id")
        stored = await bot_api.copy_message(self.storage_channel, source_chat_id, source_message_id)
        record = {
            "file_id": uuid.uuid4().hex,
            "owner_id": owner_id,
            "chat_id": self.storage_channel,
            "message_id": stored["message_id"],
            "telegram_file_id": source_media.get("file_id", ""),
            "file_unique_id": source_file_unique_id,
            "source_chat_id": source_chat_id,
            "source_message_id": source_message_id,
            "source_file_unique_id": source_file_unique_id,
            "file_size": size,
            "mime_type": mime_type,
            "filename": filename,
            "caption": message.get("caption"),
            "metadata": {
                "media_type": media_type,
                "attributes": {
                    key: value for key, value in source_media.items()
                    if key not in {"file_id", "file_unique_id"}
                },
            },
            "uploaded_at": datetime.now(timezone.utc),
        }
        logger.info("Stored webhook Telegram media", extra={"file_id": record["file_id"], "size": size})
        return record

    async def _find_duplicate(self, owner_id: int, source_file_unique_id: str | None):
        if not source_file_unique_id:
            return None
        return await self.database.files.find_one({
            "owner_id": owner_id,
            "source_file_unique_id": source_file_unique_id,
        })

    @property
    def database(self):
        return self._database

    @database.setter
    def database(self, value):
        self._database = value

    async def iter_file(self, record: dict, offset: int, length: int, chunk_size: int):
        message = await self.mtproto_client.get_messages(record["chat_id"], ids=record["message_id"])
        if not message or not message.media:
            raise FileNotFoundError("The Telegram storage message no longer exists.")
        remaining = length
        try:
            async for chunk in self.mtproto_client.iter_download(
                message.document or message.photo,
                offset=offset,
                limit=length,
                request_size=chunk_size,
            ):
                if not chunk:
                    break
                output = chunk[:remaining]
                remaining -= len(output)
                yield output
                if remaining <= 0:
                    break
        except asyncio.CancelledError:
            raise
