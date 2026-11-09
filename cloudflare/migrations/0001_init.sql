CREATE TABLE IF NOT EXISTS users (
    telegram_user_id INTEGER PRIMARY KEY,
    username TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS files (
    file_id TEXT PRIMARY KEY,
    owner_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    telegram_file_id TEXT NOT NULL,
    file_unique_id TEXT NOT NULL,
    source_chat_id INTEGER NOT NULL,
    source_message_id INTEGER NOT NULL,
    source_file_unique_id TEXT NOT NULL,
    file_size INTEGER NOT NULL,
    mime_type TEXT NOT NULL,
    filename TEXT NOT NULL,
    caption TEXT,
    metadata TEXT NOT NULL,
    uploaded_at TEXT NOT NULL,
    UNIQUE(owner_id, source_file_unique_id)
);

CREATE INDEX IF NOT EXISTS files_by_owner ON files(owner_id, uploaded_at DESC);

CREATE TABLE IF NOT EXISTS updates (
    update_id INTEGER PRIMARY KEY,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL
);