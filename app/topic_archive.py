import logging
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from telethon import TelegramClient, events, utils

from app.login import get_user_client


COMMAND_PATTERN = re.compile(r"^\s*/[a-zA-Z0-9_]+(?:@\w+)?(?:\s|$)")
logger = logging.getLogger(__name__)


class TopicArchive:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path) as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA foreign_keys=ON")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS topics (
                    topic_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    topic_name TEXT NOT NULL,
                    start_message_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    closed_at TEXT,
                    UNIQUE(chat_id, start_message_id)
                );
                CREATE TABLE IF NOT EXISTS items (
                    item_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    topic_id INTEGER NOT NULL REFERENCES topics(topic_id),
                    chat_id INTEGER NOT NULL,
                    type TEXT NOT NULL,
                    file_id TEXT NOT NULL,
                    caption TEXT NOT NULL,
                    message_id INTEGER NOT NULL,
                    date TEXT NOT NULL,
                    UNIQUE(chat_id, message_id)
                );
                CREATE TABLE IF NOT EXISTS processed_messages (
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    PRIMARY KEY(chat_id, message_id)
                );
                """
            )

    def last_processed_message_id(self, chat_id: int) -> int:
        with sqlite3.connect(self.path) as connection:
            row = connection.execute(
                "SELECT MAX(message_id) FROM processed_messages WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
        return int(row[0] or 0)

    def process_messages(self, chat_id: int, messages: list) -> list[str]:
        touched_topics = set()
        with sqlite3.connect(self.path) as connection:
            connection.execute("PRAGMA foreign_keys=ON")
            active = connection.execute(
                "SELECT topic_id FROM topics WHERE chat_id = ? AND closed_at IS NULL ORDER BY topic_id DESC LIMIT 1",
                (chat_id,),
            ).fetchone()
            active_topic_id = active[0] if active else None

            for message in messages:
                message_id = int(message.id)
                inserted = connection.execute(
                    "INSERT OR IGNORE INTO processed_messages (chat_id, message_id) VALUES (?, ?)",
                    (chat_id, message_id),
                ).rowcount
                if not inserted:
                    continue
                if getattr(message, "out", False):
                    continue

                message_date = getattr(message, "date", None) or datetime.now(timezone.utc)
                timestamp = message_date.isoformat()
                text = (getattr(message, "raw_text", None) or getattr(message, "message", None) or "").strip()
                media = getattr(message, "media", None)
                text_only = not media or media.__class__.__name__ == "MessageMediaWebPage"

                if text_only and text and not COMMAND_PATTERN.match(text):
                    if active_topic_id is not None:
                        connection.execute(
                            "UPDATE topics SET closed_at = ? WHERE topic_id = ? AND closed_at IS NULL",
                            (timestamp, active_topic_id),
                        )
                    cursor = connection.execute(
                        "INSERT INTO topics (chat_id, topic_name, start_message_id, created_at) VALUES (?, ?, ?, ?)",
                        (chat_id, text[:300], message_id, timestamp),
                    )
                    active_topic_id = cursor.lastrowid
                    touched_topics.add(active_topic_id)
                    continue

                item_type, file_id = _media_info(message)
                if item_type is not None:
                    if active_topic_id is None:
                        cursor = connection.execute(
                            "INSERT INTO topics (chat_id, topic_name, start_message_id, created_at) VALUES (?, ?, ?, ?)",
                            (chat_id, "Untitled / General", message_id, timestamp),
                        )
                        active_topic_id = cursor.lastrowid
                    connection.execute(
                        "INSERT OR IGNORE INTO items "
                        "(topic_id, chat_id, type, file_id, caption, message_id, date) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (active_topic_id, chat_id, item_type, file_id, text, message_id, timestamp),
                    )
                    touched_topics.add(active_topic_id)

        return self._summary_lines(chat_id, touched_topics)

    def _summary_lines(self, chat_id: int, touched_topics: set[int]) -> list[str]:
        if not touched_topics:
            return []
        with sqlite3.connect(self.path) as connection:
            topics = connection.execute(
                "SELECT topic_id FROM topics WHERE chat_id = ? ORDER BY topic_id",
                (chat_id,),
            ).fetchall()
            lines = []
            for number, (topic_id,) in enumerate(topics, start=1):
                if topic_id not in touched_topics:
                    continue
                counts = dict(connection.execute(
                    "SELECT type, COUNT(*) FROM items WHERE topic_id = ? GROUP BY type",
                    (topic_id,),
                ).fetchall())
                parts = []
                for kind, singular, plural in (
                    ("video", "video", "videos"),
                    ("pdf", "PDF", "PDFs"),
                    ("document", "document", "documents"),
                ):
                    if counts.get(kind):
                        label = singular if counts[kind] == 1 else plural
                        parts.append(f"{counts[kind]} {label}")
                lines.append(f"Topic {number}: {', '.join(parts) if parts else 'no media yet'}")
        return lines

    def list_topics(self, chat_id: int) -> list[dict]:
        with sqlite3.connect(self.path) as connection:
            connection.row_factory = sqlite3.Row
            topics = connection.execute(
                "SELECT topic_id, topic_name FROM topics WHERE chat_id = ? ORDER BY topic_id",
                (chat_id,),
            ).fetchall()
            result = []
            for topic in topics:
                items = connection.execute(
                    "SELECT type, file_id, caption, message_id, date FROM items WHERE topic_id = ? ORDER BY message_id",
                    (topic["topic_id"],),
                ).fetchall()
                result.append({
                    "topic_name": topic["topic_name"],
                    "chat_id": chat_id,
                    "items": [dict(item) for item in items],
                })
        return result


def _media_info(message) -> tuple[str | None, str | None]:
    document = getattr(message, "document", None)
    if not document:
        return None, None

    mime_type = (getattr(document, "mime_type", None) or "").lower()
    filename = ""
    for attribute in getattr(document, "attributes", []) or []:
        if attribute.__class__.__name__ == "DocumentAttributeFilename":
            filename = getattr(attribute, "file_name", "") or ""
            break
    if mime_type.startswith("video/") or any(
        attribute.__class__.__name__ == "DocumentAttributeVideo"
        for attribute in getattr(document, "attributes", []) or []
    ):
        item_type = "video"
    elif mime_type == "application/pdf" or filename.lower().endswith(".pdf"):
        item_type = "pdf"
    else:
        item_type = "document"
    file_id = utils.pack_bot_file_id(document)
    return item_type, file_id or str(document.id)


def register_topic_archive_handlers(client: TelegramClient, settings, application) -> None:
    configured_path = os.getenv("TOPIC_ARCHIVE_PATH", "").strip()
    path = Path(configured_path) if configured_path else settings.session_directory / "topic_archive.sqlite3"
    archive = TopicArchive(path)

    async def is_chat_admin(event) -> bool:
        sender_id = event.sender_id
        if sender_id is None:
            return False
        try:
            permissions = await client.get_permissions(event.chat_id, sender_id)
        except Exception:
            return False
        return bool(
            permissions
            and (getattr(permissions, "is_admin", False) or getattr(permissions, "is_creator", False))
        )

    @client.on(events.NewMessage(pattern=r"^/update(?:@\w+)?$", incoming=True))
    async def update_topics(event):
        if event.is_private or not (event.is_group or event.is_channel):
            await event.respond("Use /update in the group or channel whose messages should be processed.")
            return
        if not await is_chat_admin(event):
            await event.respond("Only a group or channel admin can run /update.")
            return
        user_client = get_user_client(application)
        if user_client is None:
            await event.respond("Please /login first.")
            return

        chat_id = int(event.chat_id)
        last_id = archive.last_processed_message_id(chat_id)
        summaries_by_topic = {}
        batch = []
        try:
            async for message in user_client.iter_messages(
                chat_id,
                min_id=last_id,
                max_id=event.id,
                reverse=True,
            ):
                batch.append(message)
                if len(batch) == 500:
                    for summary in archive.process_messages(chat_id, batch):
                        summaries_by_topic[summary.split(":", 1)[0]] = summary
                    batch.clear()
            if batch:
                for summary in archive.process_messages(chat_id, batch):
                    summaries_by_topic[summary.split(":", 1)[0]] = summary
        except Exception:
            logger.exception("Could not process pending chat messages", extra={"chat_id": chat_id})
            await event.respond("Could not read or process this chat's history. Check the bot's admin and history access.")
            return

        summaries = list(summaries_by_topic.values())
        if not summaries:
            await event.respond("No new messages to process.")
            return

        chunk = ""
        for summary in summaries:
            line = f"{summary}\n"
            if len(chunk) + len(line) > 3500 and chunk:
                await event.respond(chunk.rstrip())
                chunk = ""
            chunk += line
        if chunk:
            await event.respond(chunk.rstrip())