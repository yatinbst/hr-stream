import asyncio
from types import SimpleNamespace

from cryptography.fernet import Fernet

from app import login as login_module
from app.db import delete_active_session, get_active_session, save_active_session
from app.login import decrypt_session_string, encrypt_session_string, get_user_client, register_login_handlers


def test_session_string_is_encrypted_and_round_trips():
    cipher = Fernet(Fernet.generate_key())
    session_string = "telethon-session-value"

    encrypted = encrypt_session_string(cipher, session_string)

    assert encrypted != session_string
    assert decrypt_session_string(cipher, encrypted) == session_string


def test_mongo_session_repository_keeps_one_active_record():
    class FakeSessions:
        def __init__(self):
            self.record = None

        async def find_one(self, query):
            return self.record if self.record and self.record["_id"] == query["_id"] else None

        async def replace_one(self, query, record, upsert=False):
            self.record = dict(record)

        async def delete_one(self, query):
            deleted = bool(self.record and self.record["_id"] == query["_id"])
            self.record = None
            return SimpleNamespace(deleted_count=int(deleted))

    async def run():
        database = SimpleNamespace(sessions=FakeSessions())
        session = {"user_id": 42, "session_enc": "ciphertext", "phone": "+911234567890"}
        await save_active_session(database, session)
        loaded = await get_active_session(database)
        assert loaded["user_id"] == 42
        assert loaded["session_enc"] == "ciphertext"
        assert await delete_active_session(database)
        assert await get_active_session(database) is None

    asyncio.run(run())


def test_get_user_client_only_returns_an_active_client():
    user_client = object()
    application = SimpleNamespace(state=SimpleNamespace(user_client=user_client, mtproto_available=True))
    assert get_user_client(application) is user_client
    application.state.mtproto_available = False
    assert get_user_client(application) is None


def test_login_flow_deletes_inputs_and_saves_only_encrypted_session(monkeypatch):
    class FakeSessions:
        def __init__(self):
            self.record = None

        async def find_one(self, _query):
            return self.record

        async def replace_one(self, _query, record, upsert=False):
            self.record = dict(record)

        async def delete_one(self, _query):
            self.record = None
            return SimpleNamespace(deleted_count=1)

    class FakeBot:
        def __init__(self):
            self.handlers = {}

        def on(self, _event_builder):
            def register(handler):
                self.handlers[handler.__name__] = handler
                return handler
            return register

        async def send_message(self, *_args, **_kwargs):
            return None

    class FakeUserClient:
        instances = []

        def __init__(self, *_args, **_kwargs):
            self.session = object()
            self.sign_in_calls = []
            self.connected = False
            self.__class__.instances.append(self)

        async def connect(self):
            self.connected = True

        async def disconnect(self):
            self.connected = False

        async def send_code_request(self, phone):
            self.phone = phone
            return SimpleNamespace(phone_code_hash="code-hash")

        async def sign_in(self, **kwargs):
            self.sign_in_calls.append(kwargs)

        async def is_user_authorized(self):
            return True

        async def get_me(self):
            return SimpleNamespace(id=420, first_name="Admin", last_name=None, username="admin")

    class FakeStringSession:
        def __init__(self, _string=None):
            pass

        @staticmethod
        def save(_session):
            return "plain-session-string"

    class FakeEvent:
        def __init__(self, raw_text):
            self.raw_text = raw_text
            self.sender_id = 42
            self.is_private = True
            self.message = SimpleNamespace(media=None)
            self.deleted = False
            self.responses = []

        async def delete(self):
            self.deleted = True

        async def respond(self, message):
            self.responses.append(message)

    async def run():
        database = SimpleNamespace(sessions=FakeSessions())
        application = SimpleNamespace(state=SimpleNamespace(
            user_client=None,
            mtproto_available=False,
            storage=SimpleNamespace(mtproto_client=None),
            session_lock=None,
        ))
        settings = SimpleNamespace(api_id=12345, api_hash="api-hash", admin_id=42, admin_ids=(42,))
        cipher = Fernet(Fernet.generate_key())
        bot = FakeBot()
        register_login_handlers(bot, application, database, settings, cipher)

        await bot.handlers["login_command"](FakeEvent("/login"))
        phone_event = FakeEvent("+911234567890")
        await bot.handlers["login_input"](phone_event)
        otp_event = FakeEvent("1-2 3 4 5")
        await bot.handlers["login_input"](otp_event)

        assert phone_event.deleted and otp_event.deleted
        assert FakeUserClient.instances[0].sign_in_calls[0] == {
            "phone": "+911234567890",
            "code": "12345",
            "phone_code_hash": "code-hash",
        }
        stored = database.sessions.record
        assert stored["user_id"] == 420
        assert stored["session_enc"] != "plain-session-string"
        assert decrypt_session_string(cipher, stored["session_enc"]) == "plain-session-string"
        assert application.state.user_client is FakeUserClient.instances[1]
        assert any("Logged in as Admin (@admin)" in response for response in otp_event.responses)

    FakeUserClient.instances = []
    monkeypatch.setattr(login_module, "TelegramClient", FakeUserClient)
    monkeypatch.setattr(login_module, "StringSession", FakeStringSession)
    asyncio.run(run())


def test_logout_removes_undecryptable_session_and_allows_login():
    class FakeSessions:
        def __init__(self, record):
            self.record = record

        async def find_one(self, _query):
            return self.record

        async def delete_one(self, _query):
            deleted = self.record is not None
            self.record = None
            return SimpleNamespace(deleted_count=int(deleted))

    class FakeBot:
        def __init__(self):
            self.handlers = {}

        def on(self, _event_builder):
            def register(handler):
                self.handlers[handler.__name__] = handler
                return handler
            return register

    class FakeEvent:
        def __init__(self):
            self.sender_id = 42
            self.is_private = True
            self.responses = []

        async def respond(self, message):
            self.responses.append(message)

    async def run():
        encrypted_with_old_key = encrypt_session_string(Fernet(Fernet.generate_key()), "old-session")
        sessions = FakeSessions({"_id": "active", "session_enc": encrypted_with_old_key})
        database = SimpleNamespace(sessions=sessions)
        application = SimpleNamespace(state=SimpleNamespace(
            user_client=None,
            mtproto_available=False,
            storage=SimpleNamespace(mtproto_client=None),
            session_lock=None,
        ))
        settings = SimpleNamespace(api_id=12345, api_hash="api-hash", admin_id=42, admin_ids=(42,))
        bot = FakeBot()
        register_login_handlers(bot, application, database, settings, Fernet(Fernet.generate_key()))

        logout_event = FakeEvent()
        await bot.handlers["logout_command"](logout_event)

        assert sessions.record is None
        assert any("Local session deleted" in response for response in logout_event.responses)
        assert any("ENCRYPTION_KEY" in response for response in logout_event.responses)

        login_event = FakeEvent()
        await bot.handlers["login_command"](login_event)
        assert any("Send your phone number" in response for response in login_event.responses)
        await application.state.cancel_login_flow(42)

    asyncio.run(run())