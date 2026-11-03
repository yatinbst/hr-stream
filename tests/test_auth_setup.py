import asyncio
from pathlib import Path
from types import SimpleNamespace

from app import auth_setup


def test_logout_revokes_and_removes_local_session(monkeypatch, tmp_path):
    session_path = tmp_path / "user"
    session_file = Path(f"{session_path}.session")
    session_file.write_bytes(b"mock session")
    calls = []

    class FakeClient:
        async def connect(self):
            calls.append("connect")

        async def is_user_authorized(self):
            return True

        async def log_out(self):
            calls.append("logout")

        async def disconnect(self):
            calls.append("disconnect")

    settings = SimpleNamespace(
        api_id=12345,
        api_hash="api-hash",
        user_session_path=session_path,
        validate_mtproto=lambda: None,
        prepare_session_directory=lambda: None,
    )
    monkeypatch.setattr(auth_setup, "get_settings", lambda: settings)
    monkeypatch.setattr(auth_setup, "TelegramClient", lambda *args: FakeClient())

    asyncio.run(auth_setup.setup_session("logout"))

    assert calls == ["connect", "logout", "disconnect"]
    assert not session_file.exists()


def test_login_persists_session_with_private_permissions(monkeypatch, tmp_path):
    session_path = tmp_path / "user"
    session_file = Path(f"{session_path}.session")
    calls = []

    class FakeClient:
        async def start(self):
            session_file.write_bytes(b"mock session")
            calls.append("start")

        async def is_user_authorized(self):
            return True

        async def get_me(self):
            return SimpleNamespace(id=42)

        async def disconnect(self):
            calls.append("disconnect")

    settings = SimpleNamespace(
        api_id=12345,
        api_hash="api-hash",
        admin_id=42,
        user_session_path=session_path,
        validate_mtproto=lambda: None,
        prepare_session_directory=lambda: None,
    )
    monkeypatch.setattr(auth_setup, "get_settings", lambda: settings)
    monkeypatch.setattr(auth_setup, "TelegramClient", lambda *args: FakeClient())

    asyncio.run(auth_setup.setup_session("login"))

    assert calls == ["start", "disconnect"]
    assert session_file.exists()
    assert session_file.stat().st_mode & 0o777 == 0o600