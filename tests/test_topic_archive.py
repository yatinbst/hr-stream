import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

from app.topic_archive import TopicArchive, register_topic_archive_handlers


def text_message(message_id: int, text: str):
    return SimpleNamespace(
        id=message_id,
        raw_text=text,
        message=text,
        media=None,
        document=None,
        date=datetime.now(timezone.utc),
    )


def media_message(message_id: int, mime_type: str, caption: str = ""):
    return SimpleNamespace(
        id=message_id,
        raw_text=caption,
        message=caption,
        media=object(),
        document=SimpleNamespace(id=message_id * 10, mime_type=mime_type, attributes=[]),
        date=datetime.now(timezone.utc),
    )


def test_processes_topics_captions_and_deduplicates(tmp_path):
    archive = TopicArchive(tmp_path / "topics.sqlite3")
    batch = [
        text_message(1, "Unit A"),
        media_message(2, "video/mp4"),
        media_message(3, "application/pdf", "Lecture notes"),
        text_message(4, "Unit B"),
        media_message(5, "video/mp4", "Second lecture"),
    ]

    summaries = archive.process_messages(-1001, batch)

    assert summaries == [
        "Topic 1: 1 video, 1 PDF",
        "Topic 2: 1 video",
    ]
    topics = archive.list_topics(-1001)
    assert topics[0]["items"][1]["caption"] == "Lecture notes"
    assert topics[1]["items"][0]["caption"] == "Second lecture"
    assert archive.process_messages(-1001, batch) == []


def test_media_before_first_topic_uses_general_topic(tmp_path):
    archive = TopicArchive(tmp_path / "topics.sqlite3")

    summaries = archive.process_messages(-1002, [media_message(1, "application/pdf")])

    topic = archive.list_topics(-1002)[0]
    assert topic["topic_name"] == "Untitled / General"
    assert topic["items"][0]["file_id"] == "10"
    assert summaries == ["Topic 1: 1 PDF"]


def test_commands_do_not_start_topics(tmp_path):
    archive = TopicArchive(tmp_path / "topics.sqlite3")

    assert archive.process_messages(-1003, [text_message(1, "/update")]) == []
    assert archive.list_topics(-1003) == []


def test_bot_messages_do_not_become_topics(tmp_path):
    archive = TopicArchive(tmp_path / "topics.sqlite3")
    own_message = text_message(1, "Bot status message")
    own_message.out = True

    assert archive.process_messages(-1004, [own_message]) == []
    assert archive.list_topics(-1004) == []


def test_update_requires_chat_admin(tmp_path):
    class FakeClient:
        is_admin = False

        def on(self, _event_builder):
            return lambda handler: setattr(self, "handler", handler) or handler

        async def get_permissions(self, _chat_id, _sender_id):
            return SimpleNamespace(is_admin=self.is_admin, is_creator=False)

        async def iter_messages(self, *_args, **_kwargs):
            if False:
                yield None

    async def invoke(client, is_group):
        responses = []

        async def respond(message):
            responses.append(message)

        event = SimpleNamespace(
            is_private=False,
            is_group=is_group,
            is_channel=not is_group,
            sender_id=99,
            chat_id=-1005,
            id=20,
            respond=respond,
        )
        await client.handler(event)
        return responses

    client = FakeClient()
    settings = SimpleNamespace(session_directory=tmp_path, admin_id=42)
    application = SimpleNamespace(state=SimpleNamespace(user_client=client, mtproto_available=True))
    register_topic_archive_handlers(client, settings, application)

    for is_group in (True, False):
        assert asyncio.run(invoke(client, is_group)) == ["Only a group or channel admin can run /update."]
    client.is_admin = True
    for is_group in (True, False):
        assert asyncio.run(invoke(client, is_group)) == ["No new messages to process."]