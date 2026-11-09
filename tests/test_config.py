import os
import stat

import pytest

from app.config import ConfigurationError, Settings


def set_valid_environment(monkeypatch):
    values = {
        "API_ID": "12345",
        "API_HASH": "telegram-api-hash",
        "BOT_TOKEN": "12345:bot-token",
        "ADMIN_IDS": "987654321, 987654322",
        "MONGO_URI": "mongodb://localhost:27017/hr_stream",
        "DB_NAME": "hr_stream",
        "ENCRYPTION_KEY": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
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
    assert settings.admin_ids == (987654321, 987654322)
    assert settings.storage_channel_id == -1001234567890
    assert settings.mongo_db_url == "mongodb://localhost:27017/hr_stream"
    assert settings.mongo_db_name == "hr_stream"


def test_settings_repr_does_not_expose_credentials(monkeypatch):
    set_valid_environment(monkeypatch)
    monkeypatch.setenv("ENCRYPTION_KEY", "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")

    representation = repr(Settings.from_environment())

    assert "telegram-api-hash" not in representation
    assert "12345:bot-token" not in representation
    assert "mongodb://localhost:27017/hr_stream" not in representation
    assert "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=" not in representation


def test_supports_legacy_admin_and_mongo_environment_names(monkeypatch):
    set_valid_environment(monkeypatch)
    monkeypatch.delenv("ADMIN_IDS")
    monkeypatch.delenv("MONGO_URI")
    monkeypatch.setenv("ADMIN_ID", "987654321")
    monkeypatch.setenv("MONGO_DB_URL", "mongodb://localhost:27017/legacy")

    settings = Settings.from_environment()
    assert settings.admin_ids == (987654321,)
    assert settings.mongo_db_url == "mongodb://localhost:27017/legacy"


def test_supports_database_url_owner_id_and_runtime_settings(monkeypatch):
    set_valid_environment(monkeypatch)
    monkeypatch.delenv("ADMIN_IDS")
    monkeypatch.setenv("ADMIN_ID", "")
    monkeypatch.setenv("OWNER_ID", "7654321")
    monkeypatch.setenv("DATABASE_URL", "mongodb://localhost:27017/new-name")
    monkeypatch.setenv("DEPLOYMENT_MODE", "webhook")
    monkeypatch.setenv("WEBHOOK_URL", "https://stream.example.com/telegram/webhook")
    monkeypatch.setenv("WEBHOOK_SECRET", "webhook_secret-123")
    monkeypatch.setenv("BASE_URL", "https://stream.example.com/")
    monkeypatch.setenv("PORT", "9000")

    settings = Settings.from_environment()

    settings.validate_runtime()
    assert settings.admin_id == 7654321
    assert settings.mongo_db_url == "mongodb://localhost:27017/new-name"
    assert settings.deployment_mode == "webhook"
    assert settings.webhook_url == "https://stream.example.com/telegram/webhook"
    assert settings.base_url == "https://stream.example.com"
    assert settings.port == 9000


def test_owner_id_takes_precedence_over_legacy_admin_id(monkeypatch):
    set_valid_environment(monkeypatch)
    monkeypatch.delenv("ADMIN_IDS")
    monkeypatch.setenv("ADMIN_ID", "111")
    monkeypatch.setenv("OWNER_ID", "222")

    assert Settings.from_environment().admin_id == 222


def test_webhook_mode_requires_https_url_and_secret(monkeypatch):
    set_valid_environment(monkeypatch)
    monkeypatch.setenv("DEPLOYMENT_MODE", "webhook")
    monkeypatch.setenv("WEBHOOK_URL", "http://stream.example.com/telegram/webhook")
    monkeypatch.setenv("WEBHOOK_SECRET", "secret")

    with pytest.raises(ConfigurationError, match="WEBHOOK_URL must use HTTPS"):
        Settings.from_environment().validate_runtime()


def test_missing_values_report_required_environment_names():
    with pytest.raises(ConfigurationError, match="API_ID.*API_HASH.*BOT_TOKEN.*ADMIN_IDS.*DATABASE_URL.*STORAGE_CHANNEL_ID.*ENCRYPTION_KEY"):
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