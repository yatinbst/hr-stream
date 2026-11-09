import asyncio
import re
import time
from datetime import datetime, timezone

from cryptography.fernet import Fernet, InvalidToken
from telethon import TelegramClient, errors, events
from telethon.sessions import StringSession

from app.db import delete_active_session, get_active_session, save_active_session


FLOW_TIMEOUT_SECONDS = 300
PHONE_PATTERN = re.compile(r"^\+[1-9]\d{7,14}$")


def get_user_client(application) -> TelegramClient | None:
    client = getattr(application.state, "user_client", None)
    if client is None or not getattr(application.state, "mtproto_available", False):
        return None
    return client


def encrypt_session_string(cipher: Fernet, session_string: str) -> str:
    return cipher.encrypt(session_string.encode("utf-8")).decode("ascii")


def decrypt_session_string(cipher: Fernet, encrypted_session: str) -> str:
    return cipher.decrypt(encrypted_session.encode("ascii")).decode("utf-8")


def _is_admin(event, settings) -> bool:
    admin_ids = settings.admin_ids or ((settings.admin_id,) if settings.admin_id else ())
    return event.sender_id in admin_ids


async def load_saved_user_client(database, settings, cipher: Fernet) -> TelegramClient | None:
    record = await get_active_session(database)
    if not record:
        return None
    try:
        session_string = decrypt_session_string(cipher, record["session_enc"])
    except (InvalidToken, KeyError, UnicodeError) as exc:
        raise RuntimeError("Stored Telegram session cannot be decrypted; verify ENCRYPTION_KEY.") from exc

    user_client = TelegramClient(StringSession(session_string), settings.api_id, settings.api_hash)
    try:
        await user_client.connect()
        if not await user_client.is_user_authorized():
            await user_client.disconnect()
            await delete_active_session(database)
            return None
        return user_client
    except Exception:
        await user_client.disconnect()
        raise RuntimeError("Stored Telegram session could not be started.") from None


def register_login_handlers(client: TelegramClient, application, database, settings, cipher: Fernet) -> None:
    flows: dict[int, dict] = {}
    session_lock = getattr(application.state, "session_lock", None) or asyncio.Lock()
    application.state.session_lock = session_lock

    async def close_flow(user_id: int, flow: dict) -> None:
        if flows.get(user_id) is flow:
            flows.pop(user_id, None)
        timeout_task = flow.get("timeout_task")
        if timeout_task and timeout_task is not asyncio.current_task():
            timeout_task.cancel()
        temp_client = flow.get("client")
        flow["client"] = None
        if temp_client:
            try:
                await temp_client.disconnect()
            except Exception:
                pass

    async def cancel_login_flow(user_id: int) -> bool:
        flow = flows.get(user_id)
        if not flow:
            return False
        await close_flow(user_id, flow)
        return True

    application.state.cancel_login_flow = cancel_login_flow

    async def expire_flow(user_id: int, flow: dict) -> None:
        try:
            await asyncio.sleep(FLOW_TIMEOUT_SECONDS)
            if flows.get(user_id) is flow:
                await close_flow(user_id, flow)
                try:
                    await client.send_message(user_id, "Login timed out. Send /login to start again.")
                except Exception:
                    pass
        except asyncio.CancelledError:
            return

    async def admin_private_only(event) -> bool:
        if not event.is_private:
            await event.respond("Use this command in a private chat with the bot.")
            return False
        if not _is_admin(event, settings):
            await event.respond("Admin only.")
            return False
        return True

    async def delete_secret_message(event, user_id: int, flow: dict) -> bool:
        try:
            await event.delete()
            return True
        except Exception:
            await close_flow(user_id, flow)
            await event.respond("Login cancelled because the sensitive message could not be deleted.")
            return False

    async def send_code_request(flow: dict) -> None:
        if flow.get("client") is None:
            flow["client"] = TelegramClient(StringSession(), settings.api_id, settings.api_hash)
            await flow["client"].connect()
        sent_code = await flow["client"].send_code_request(flow["phone"])
        flow["phone_code_hash"] = sent_code.phone_code_hash
        flow["state"] = "CODE"

    async def complete_login(event, user_id: int, flow: dict) -> None:
        temp_client = flow["client"]
        user_client = None
        saved = False
        try:
            account = await temp_client.get_me()
            session_string = StringSession.save(temp_client.session)
            if not account or not session_string:
                raise RuntimeError("Telegram did not return an authorized session.")
            record = {
                "user_id": account.id,
                "session_enc": encrypt_session_string(cipher, session_string),
                "phone": flow["phone"],
                "created_at": datetime.now(timezone.utc),
            }
            async with session_lock:
                if await get_active_session(database):
                    await event.respond("A Telegram user session is already saved. Run /logout first.")
                    await close_flow(user_id, flow)
                    return
                await save_active_session(database, record)
                saved = True

            await close_flow(user_id, flow)
            user_client = TelegramClient(StringSession(session_string), settings.api_id, settings.api_hash)
            await user_client.connect()
            if not await user_client.is_user_authorized():
                raise RuntimeError("Telegram did not authorize the saved user session.")
            account = await user_client.get_me()
            application.state.user_client = user_client
            application.state.mtproto_available = True
            application.state.storage.mtproto_client = user_client
            name = " ".join(part for part in (account.first_name, account.last_name) if part) or "Unknown"
            username = f" (@{account.username})" if account.username else ""
            await event.respond(f"✅ Logged in as {name}{username}")
        except Exception:
            if user_client:
                try:
                    await user_client.disconnect()
                except Exception:
                    pass
            if saved:
                await delete_active_session(database)
            await close_flow(user_id, flow)
            await event.respond("Login could not be completed. Please send /login and try again.")

    @client.on(events.NewMessage(pattern=r"^/login(?:@\w+)?$", incoming=True))
    async def login_command(event):
        if not await admin_private_only(event):
            return
        if get_user_client(application):
            await event.respond("Already logged in. Run /logout before logging in again.")
            return
        if await get_active_session(database):
            await event.respond("A saved session already exists. Run /logout first.")
            return
        if flows.get(event.sender_id):
            await event.respond("Login is already in progress. Use /cancel to abort it.")
            return
        flow = {"state": "PHONE", "created_at": time.monotonic(), "phone": None, "client": None}
        flows[event.sender_id] = flow
        flow["timeout_task"] = asyncio.create_task(expire_flow(event.sender_id, flow))
        await event.respond("Send your phone number with country code (+91XXXXXXXXXX)")

    @client.on(events.NewMessage(pattern=r"^/resend(?:@\w+)?$", incoming=True))
    async def resend_code_command(event):
        if not await admin_private_only(event):
            return
        flow = flows.get(event.sender_id)
        if not flow or flow.get("state") != "CODE":
            await event.respond("There is no code request to resend. Send /login first.")
            return
        if time.monotonic() - flow["created_at"] >= FLOW_TIMEOUT_SECONDS:
            await close_flow(event.sender_id, flow)
            await event.respond("Login timed out. Send /login to start again.")
            return
        try:
            await send_code_request(flow)
            await event.respond("A new code was sent. Enter the OTP; spaces and dashes are allowed.")
        except errors.FloodWaitError as exc:
            await event.respond(f"Telegram asked you to wait {exc.seconds} seconds before retrying.")
        except errors.PhoneNumberInvalidError:
            await event.respond("That phone number is invalid. Use /cancel and start /login again.")
        except errors.ApiIdInvalidError:
            await close_flow(event.sender_id, flow)
            await event.respond("Telegram rejected API_ID or API_HASH. Check the server configuration.")
        except Exception:
            await close_flow(event.sender_id, flow)
            await event.respond("Could not resend the code. Send /login to try again.")

    @client.on(events.NewMessage(incoming=True, func=lambda event: event.is_private and event.sender_id in flows and not event.message.media))
    async def login_input(event):
        user_id = event.sender_id
        flow = flows.get(user_id)
        if not flow:
            return
        text = (event.raw_text or "").strip()
        if not text or text.startswith("/"):
            return
        if time.monotonic() - flow["created_at"] >= FLOW_TIMEOUT_SECONDS:
            await close_flow(user_id, flow)
            await event.respond("Login timed out. Send /login to start again.")
            return
        if not await delete_secret_message(event, user_id, flow):
            return

        if flow["state"] == "PHONE":
            if not PHONE_PATTERN.fullmatch(text):
                await event.respond("Invalid phone format. Include the country code, for example +91XXXXXXXXXX.")
                return
            flow["phone"] = text
            try:
                await send_code_request(flow)
                await event.respond("Enter the OTP. Send it with spaces or dashes (e.g. 1 2 3 4 5)")
            except errors.PhoneNumberInvalidError:
                await event.respond("Telegram says that phone number is invalid. Send another number with country code.")
            except errors.FloodWaitError as exc:
                await event.respond(f"Telegram asked you to wait {exc.seconds} seconds before retrying.")
            except errors.ApiIdInvalidError:
                await close_flow(user_id, flow)
                await event.respond("Telegram rejected API_ID or API_HASH. Check the server configuration.")
            except Exception:
                await close_flow(user_id, flow)
                await event.respond("Could not send a login code. Check Telegram connectivity and try /login again.")
            return

        if flow["state"] == "CODE":
            code = re.sub(r"[\s-]", "", text)
            if not code.isdigit():
                await event.respond("OTP must contain digits only. Send the code again.")
                return
            try:
                await flow["client"].sign_in(
                    phone=flow["phone"],
                    code=code,
                    phone_code_hash=flow["phone_code_hash"],
                )
            except errors.SessionPasswordNeededError:
                flow["state"] = "PASSWORD"
                await event.respond("Two-step verification is enabled. Send your 2FA password.")
            except errors.PhoneCodeInvalidError:
                await event.respond("That OTP is invalid. Send the correct code.")
            except errors.PhoneCodeExpiredError:
                await event.respond("That OTP expired. Send /resend to request a new code.")
            except errors.FloodWaitError as exc:
                await event.respond(f"Telegram asked you to wait {exc.seconds} seconds before retrying.")
            except errors.ApiIdInvalidError:
                await close_flow(user_id, flow)
                await event.respond("Telegram rejected API_ID or API_HASH. Check the server configuration.")
            except Exception:
                await close_flow(user_id, flow)
                await event.respond("Telegram could not verify the code. Send /login to try again.")
            else:
                await complete_login(event, user_id, flow)
            return

        if flow["state"] == "PASSWORD":
            try:
                await flow["client"].sign_in(password=text)
            except errors.PasswordHashInvalidError:
                await event.respond("That 2FA password is incorrect. Send it again.")
            except errors.FloodWaitError as exc:
                await event.respond(f"Telegram asked you to wait {exc.seconds} seconds before retrying.")
            except Exception:
                await close_flow(user_id, flow)
                await event.respond("Telegram could not verify the 2FA password. Send /login to try again.")
            else:
                await complete_login(event, user_id, flow)

    @client.on(events.NewMessage(pattern=r"^/logout(?:@\w+)?$", incoming=True))
    async def logout_command(event):
        if not await admin_private_only(event):
            return
        await cancel_login_flow(event.sender_id)
        async with session_lock:
            user_client = get_user_client(application)
            try:
                saved_session = await get_active_session(database)
            except Exception:
                await event.respond("Could not access the saved session record. Check database connectivity and try /logout again.")
                return
            if user_client is None and not saved_session:
                await event.respond("You are not logged in.")
                return

            remote_logout_confirmed = False
            remote_logout_problem = "Telegram could not confirm logout of the old session."
            client_to_disconnect = user_client
            if user_client is None and saved_session:
                try:
                    session_string = decrypt_session_string(cipher, saved_session["session_enc"])
                    client_to_disconnect = TelegramClient(
                        StringSession(session_string), settings.api_id, settings.api_hash
                    )
                    await client_to_disconnect.connect()
                    if await client_to_disconnect.is_user_authorized():
                        await client_to_disconnect.log_out()
                    remote_logout_confirmed = True
                except (InvalidToken, KeyError, UnicodeError):
                    remote_logout_problem = "The saved session could not be decrypted; verify ENCRYPTION_KEY."
                except Exception:
                    remote_logout_problem = "Telegram remote logout could not be confirmed because the session could not connect."
            elif user_client:
                try:
                    await user_client.log_out()
                    remote_logout_confirmed = True
                except Exception:
                    remote_logout_problem = "Telegram remote logout failed or could not be confirmed."

            if client_to_disconnect:
                try:
                    await client_to_disconnect.disconnect()
                except Exception:
                    pass
            application.state.user_client = None
            application.state.mtproto_available = False
            application.state.storage.mtproto_client = None

            try:
                await delete_active_session(database)
            except Exception:
                await event.respond(
                    "Telegram logout was attempted, but the local session record could not be deleted. "
                    "Check database connectivity; /login will remain blocked until the record is removed."
                )
                return

            if remote_logout_confirmed:
                await event.respond("✅ Local session deleted and Telegram logout confirmed. Send /login to connect again.")
            else:
                await event.respond(
                    f"Local session deleted. {remote_logout_problem} You can send /login now; "
                    "if needed, revoke the old device from Telegram Settings > Devices."
                )

    @client.on(events.NewMessage(pattern=r"^/status(?:@\w+)?$", incoming=True))
    async def status_command(event):
        if not await admin_private_only(event):
            return
        user_client = get_user_client(application)
        if user_client is None:
            await event.respond("Not logged in")
            return
        try:
            account = await user_client.get_me()
        except Exception:
            await event.respond("Not logged in")
            return
        name = " ".join(part for part in (account.first_name, account.last_name) if part) or "Unknown"
        username = f" (@{account.username})" if account.username else ""
        await event.respond(f"Logged in as {name}{username}")