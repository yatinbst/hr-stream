import asyncio
import argparse
import os
from pathlib import Path

from telethon import TelegramClient
from telethon.sessions import StringSession

from app.config import get_settings


async def setup_session(action: str) -> None:
    settings = get_settings()
    settings.validate_mtproto()
    settings.prepare_session_directory()
    client = TelegramClient(str(settings.user_session_path), settings.api_id, settings.api_hash)
    try:
        session_file = f"{settings.user_session_path}.session"
        if action == "logout":
            await client.connect()
            if await client.is_user_authorized():
                await client.log_out()
            else:
                await client.disconnect()
            Path(session_file).unlink(missing_ok=True)
            Path(f"{session_file}-journal").unlink(missing_ok=True)
            print("Telegram user session logged out and local session file removed.")
            return

        if action == "export":
            await client.connect()
            if not await client.is_user_authorized():
                raise RuntimeError("Telegram user session is not authorized")
            account = await client.get_me()
            if not account or account.id != settings.admin_id:
                raise RuntimeError("The logged-in Telegram account does not match ADMIN_ID")
            session_string = StringSession.save(client.session)
            if not session_string:
                raise RuntimeError("Telegram did not provide an exportable user session")
            print(session_string)
            return

        await client.start()
        if not await client.is_user_authorized():
            raise RuntimeError("Telegram did not authorize this session")
        account = await client.get_me()
        if not account or account.id != settings.admin_id:
            await client.log_out()
            raise RuntimeError("The logged-in Telegram account does not match ADMIN_ID; the session was logged out.")
        if os.path.exists(session_file):
            os.chmod(session_file, 0o600)
        print("Telegram user session is authorized and stored with private file permissions.")
    finally:
        await client.disconnect()


def main() -> None:
    parser = argparse.ArgumentParser(description="Manage the Telegram MTProto user session")
    parser.add_argument("action", nargs="?", choices=("login", "logout", "export"), default="login")
    args = parser.parse_args()
    asyncio.run(setup_session(args.action))


if __name__ == "__main__":
    main()