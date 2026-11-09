import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import MAX_UPLOAD_BYTES
from app.telegram_storage import TelegramStorage


class FakeFiles:
    async def find_one(self, query):
        return None


class FakeBotClient:
    def __init__(self, content=b"video-data"):
        self.content = content
        self.download_called = False
        self.send_called = False
        self.sent_media = None
        self.sent_caption = None

    async def download_media(self, message, file, progress_callback=None):
        self.download_called = True
        Path(file).write_bytes(self.content)
        if progress_callback:
            progress_callback(len(self.content), len(self.content))
        return file

    async def send_file(self, entity, file, **kwargs):
        self.send_called = True
        self.sent_media = file
        self.sent_caption = kwargs.get("caption")
        return SimpleNamespace(
            id=77,
            document=SimpleNamespace(size=getattr(getattr(file, "document", None), "size", 0), id=9001),
            photo=None,
        )


class FakeMtprotoClient:
    def __init__(self):
        self.send_called = False
        self.path_during_send = None

    async def send_file(self, entity, file, **kwargs):
        self.send_called = True
        self.path_during_send = Path(file)
        assert self.path_during_send.is_file()
        if kwargs["progress_callback"]:
            size = self.path_during_send.stat().st_size
            kwargs["progress_callback"](size, size)
        return SimpleNamespace(
            id=77,
            document=SimpleNamespace(size=self.path_during_send.stat().st_size, id=9001),
            photo=None,
        )


class FakeBotAPI:
    def __init__(self):
        self.copy_args = None

    async def copy_message(self, chat_id, from_chat_id, message_id):
        self.copy_args = (chat_id, from_chat_id, message_id)
        return {"message_id": 77}


def make_message(size=10):
    document = SimpleNamespace(
        id=1234,
        attributes=[SimpleNamespace(file_name="lesson.mp4")],
        size=size,
        mime_type="video/mp4",
    )
    return SimpleNamespace(
        media=object(),
        document=document,
        photo=None,
        id=55,
        chat_id=42,
        message="Original lesson caption",
    )


def test_upload_reuses_incoming_media_without_download_or_second_upload():
    async def run():
        bot_client = FakeBotClient()
        mtproto_client = FakeMtprotoClient()
        storage = TelegramStorage(bot_client, mtproto_client, -100123, 1024)
        storage.database = SimpleNamespace(files=FakeFiles())
        message = make_message()

        record = await storage.store_message(message, 42)

        assert not bot_client.download_called
        assert bot_client.send_called
        assert bot_client.sent_media is message.media
        assert bot_client.sent_caption == "Original lesson caption"
        assert not mtproto_client.send_called
        assert record["file_size"] == 10
        assert record["chat_id"] == -100123
        assert record["source_chat_id"] == 42
        assert record["source_message_id"] == 55
        assert record["source_file_unique_id"] == "1234"
        assert record["caption"] == "Original lesson caption"
        assert record["metadata"]["attributes"] == [{"file_name": "lesson.mp4"}]

    asyncio.run(run())


def test_upload_limit_is_two_gibibytes():
    assert MAX_UPLOAD_BYTES == 2 * 1024**3


def test_exactly_two_gibibytes_are_copied_without_download_or_staging():
    async def run():
        bot_client = FakeBotClient()
        mtproto_client = FakeMtprotoClient()
        storage = TelegramStorage(bot_client, mtproto_client, -100123, MAX_UPLOAD_BYTES)
        storage.database = SimpleNamespace(files=FakeFiles())

        record = await storage.store_message(make_message(size=MAX_UPLOAD_BYTES), 42)

        assert bot_client.send_called
        assert not bot_client.download_called
        assert not mtproto_client.send_called
        assert record["file_size"] == MAX_UPLOAD_BYTES

    asyncio.run(run())


def test_upload_over_limit_is_rejected_before_download():
    async def run():
        bot_client = FakeBotClient()
        mtproto_client = FakeMtprotoClient()
        storage = TelegramStorage(bot_client, mtproto_client, -100123, 8)
        storage.database = SimpleNamespace(files=FakeFiles())

        with pytest.raises(ValueError, match="configured upload limit"):
            await storage.store_message(make_message(size=9), 42)

        assert not bot_client.download_called
        assert not bot_client.send_called
        assert not mtproto_client.send_called

    asyncio.run(run())


def test_webhook_copy_preserves_bot_api_identifiers_and_caption():
    async def run():
        api = FakeBotAPI()
        storage = TelegramStorage(None, None, -100123, 1024)
        storage.database = SimpleNamespace(files=FakeFiles())
        message = {
            "message_id": 55,
            "chat": {"id": 42},
            "caption": "Original caption",
            "video": {
                "file_id": "telegram-file-id",
                "file_unique_id": "telegram-unique-id",
                "file_size": 10,
                "mime_type": "video/mp4",
                "file_name": "lesson.mp4",
                "duration": 12,
                "width": 640,
                "height": 360,
            },
        }

        record = await storage.store_webhook_message(message, 42, api)

        assert api.copy_args == (-100123, 42, 55)
        assert record["chat_id"] == -100123
        assert record["message_id"] == 77
        assert record["telegram_file_id"] == "telegram-file-id"
        assert record["file_unique_id"] == "telegram-unique-id"
        assert record["source_file_unique_id"] == "telegram-unique-id"
        assert record["caption"] == "Original caption"
        assert record["metadata"]["attributes"]["duration"] == 12

    asyncio.run(run())