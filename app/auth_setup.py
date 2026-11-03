import asyncio
import os

from telethon import TelegramClient

from app.config import get_settings


async def setup_session() -> None:
    settings = get_settings()
    settings.validate_runtime()
    settings.prepare_session_directory()
    client = TelegramClient(str(settings.user_session_path), settings.api_id, settings.api_hash)
    try:
        await client.start()
        if not await client.is_user_authorized():
            raise RuntimeError("Telegram did not authorize this session")
        session_file = f"{settings.user_session_path}.session"
        if os.path.exists(session_file):
            os.chmod(session_file, 0o600)
        print("Telegram user session is authorized and stored with private file permissions.")
    finally:
        await client.disconnect()


def main() -> None:
    asyncio.run(setup_session())


if __name__ == "__main__":
    main()