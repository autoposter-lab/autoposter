import pytest
from pydantic import ValidationError

from src.settings import DatabaseSettings, Settings


def test_database_settings_read_dotenv_without_other_credentials(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(
        "DATABASE_URL=postgresql://test:test@localhost/example\nOPENAI_API_KEY=\n",
        encoding="utf-8",
    )

    settings = DatabaseSettings()

    assert settings.database_url.drivername == "postgresql+psycopg"
    assert settings.database_url.database == "example"
    assert settings.database_url.password == "test"


def test_settings_read_separate_proxy_urls(tmp_path, monkeypatch):
    values = {
        "TELEGRAM_BOT_TOKEN": "123456:TEST_TOKEN",
        "TELEGRAM_EDITOR_IDS": "[123456]",
        "TELEGRAM_PROXY_URL": "http://localhost:7891",
        "OPENAI_API_KEY": "test-key",
        "DATABASE_URL": "postgresql+psycopg://test:test@localhost/example",
        "OPENAI_PROXY_URL": "http://localhost:7890",
    }
    for key in values:
        monkeypatch.delenv(key, raising=False)

    env_file = tmp_path / ".env"
    env_file.write_text("".join(f"{key}={value}\n" for key, value in values.items()), encoding="utf-8")

    settings = Settings(_env_file=env_file)

    assert settings.openai_proxy_url == "http://localhost:7890"
    assert settings.telegram_proxy_url == "http://localhost:7891"


def test_shared_context_budget_accepts_previous_variable_name(tmp_path, monkeypatch):
    values = {
        "TELEGRAM_BOT_TOKEN": "123456:TEST_TOKEN",
        "TELEGRAM_EDITOR_IDS": "[123456]",
        "OPENAI_API_KEY": "test-key",
        "DATABASE_URL": "postgresql+psycopg://test:test@localhost/example",
        "OPENAI_GROUNDED_CONTEXT_TOKENS": "32000",
    }
    for key in (*values, "OPENAI_CONTEXT_TOKENS"):
        monkeypatch.delenv(key, raising=False)

    env_file = tmp_path / ".env"
    env_file.write_text("".join(f"{key}={value}\n" for key, value in values.items()), encoding="utf-8")

    assert Settings(_env_file=env_file).openai_context_tokens == 32000
    monkeypatch.setenv("OPENAI_CONTEXT_TOKENS", "64000")
    assert Settings(_env_file=env_file).openai_context_tokens == 64000


def test_test_channel_is_optional_and_uses_a_numeric_channel_id(tmp_path, monkeypatch):
    values = {
        "TELEGRAM_BOT_TOKEN": "123456:TEST_TOKEN",
        "TELEGRAM_EDITOR_IDS": "[123456]",
        "OPENAI_API_KEY": "test-key",
        "DATABASE_URL": "postgresql+psycopg://test:test@localhost/example",
        "TELEGRAM_TEST_CHANNEL_ID": "",
    }
    for key in values:
        monkeypatch.delenv(key, raising=False)

    env_file = tmp_path / ".env"
    env_file.write_text("".join(f"{key}={value}\n" for key, value in values.items()), encoding="utf-8")

    assert Settings(_env_file=env_file).telegram_test_channel_id is None
    monkeypatch.setenv("TELEGRAM_TEST_CHANNEL_ID", "-1001234567890")
    assert Settings(_env_file=env_file).telegram_test_channel_id == -1001234567890


def test_personal_channel_mode_is_mutually_exclusive_with_fixed_destination(tmp_path, monkeypatch):
    values = {
        "TELEGRAM_BOT_TOKEN": "123456:TEST_TOKEN",
        "TELEGRAM_EDITOR_IDS": "[123456]",
        "OPENAI_API_KEY": "test-key",
        "DATABASE_URL": "postgresql+psycopg://test:test@localhost/example",
        "TELEGRAM_PERSONAL_CHANNELS": "true",
        "TELEGRAM_TEST_CHANNEL_ID": "",
    }
    for key in values:
        monkeypatch.delenv(key, raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text("".join(f"{key}={value}\n" for key, value in values.items()), encoding="utf-8")
    assert Settings(_env_file=env_file).telegram_personal_channels

    monkeypatch.setenv("TELEGRAM_TEST_CHANNEL_ID", "-1001234567890")
    with pytest.raises(ValidationError, match="TELEGRAM_TEST_CHANNEL_ID"):
        Settings(_env_file=env_file)
