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

        existing = await self._find_duplicate(owner_id, filename, size, mime_type)
        if existing:
            return existing

        attempts = 0
        source_message = message
        while True:
            try:
                stored = await self.bot_client.send_file(
                    self.storage_channel,
                    source_message.media,
                    caption=f"hr-stream:{owner_id}:{filename}",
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
        stored_size = int(getattr(stored_document, "size", 0) or size)
        record = {
            "file_id": uuid.uuid4().hex,
            "owner_id": owner_id,
            "chat_id": self.storage_channel,
            "message_id": stored.id,
            "telegram_file_id": str(getattr(stored_document or stored_photo, "id", "")),
            "file_size": stored_size,
            "mime_type": mime_type,
            "filename": filename,
            "uploaded_at": datetime.now(timezone.utc),
        }
        logger.info("Stored Telegram media", extra={"file_id": record["file_id"], "size": stored_size})
        return record

    async def _find_duplicate(self, owner_id: int, filename: str, size: int, mime_type: str):
        return await self.database.files.find_one({
            "owner_id": owner_id,
            "filename": filename,
            "file_size": size,
            "mime_type": mime_type,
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
