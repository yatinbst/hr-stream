import os
import stat

import pytest

from app.config import ConfigurationError, Settings


def set_valid_environment(monkeypatch):
    values = {
        "API_ID": "12345",
        "API_HASH": "telegram-api-hash",
        "BOT_TOKEN": "12345:bot-token",
        "ADMIN_ID": "987654321",
        "MONGO_DB_URL": "mongodb://localhost:27017/hr_stream",
        "STORAGE_CHANNEL_ID": "-1001234567890",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)


def test_loads_only_requested_names_and_accepts_negative_channel_id(monkeypatch):
    set_valid_environment(monkeypatch)

    settings = Settings.from_environment()

    settings.validate_runtime()
    assert settings.api_id == 12345
    assert settings.admin_id == 987654321
    assert settings.storage_channel_id == -1001234567890
    assert settings.mongo_db_url == "mongodb://localhost:27017/hr_stream"


def test_settings_repr_does_not_expose_credentials(monkeypatch):
    set_valid_environment(monkeypatch)
    monkeypatch.setenv("TELEGRAM_USER_SESSION", "private-session-string")

    representation = repr(Settings.from_environment())

    assert "telegram-api-hash" not in representation
    assert "12345:bot-token" not in representation
    assert "mongodb://localhost:27017/hr_stream" not in representation
    assert "private-session-string" not in representation


def test_loads_optional_hosted_telegram_session(monkeypatch):
    set_valid_environment(monkeypatch)
    monkeypatch.setenv("TELEGRAM_USER_SESSION", "hosted-session-string")

    assert Settings.from_environment().telegram_user_session == "hosted-session-string"


def test_missing_values_report_required_environment_names():
    with pytest.raises(ConfigurationError, match="API_ID.*API_HASH.*BOT_TOKEN.*ADMIN_ID.*MONGO_DB_URL.*STORAGE_CHANNEL_ID"):
        Settings(0, "", "", 0, "", 0).validate_runtime()


def test_non_integer_ids_fail_clearly(monkeypatch):
    set_valid_environment(monkeypatch)
    monkeypatch.setenv("STORAGE_CHANNEL_ID", "not-an-integer")

    with pytest.raises(ConfigurationError, match="STORAGE_CHANNEL_ID must be an integer"):
        Settings.from_environment()


def test_mtproto_validation_does_not_require_mongo_or_bot_settings():
    settings = Settings(12345, "api-hash", "", 0, "", 0)

    settings.validate_mtproto()


def test_session_directory_is_created_with_private_permissions(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", os.fspath(tmp_path))
    settings = Settings(12345, "hash", "bot", 42, "mongodb://localhost/db", -100123)

    settings.prepare_session_directory()

    assert stat.S_IMODE(settings.session_directory.stat().st_mode) == 0o700