from pathlib import Path
from typing import Annotated

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError


class DatabaseSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        arbitrary_types_allowed=True,
        hide_input_in_errors=True,
    )

    database_url: Annotated[URL, NoDecode]

    @field_validator("database_url", mode="before")
    @classmethod
    def validate_database_url(cls, value: str | URL) -> URL:
        try:
            url = make_url(value)
        except ArgumentError:
            raise ValueError("укажи корректный адрес PostgreSQL") from None

        if url.drivername == "postgresql":
            return url.set(drivername="postgresql+psycopg")
        if url.drivername != "postgresql+psycopg":
            raise ValueError("используй адрес с драйвером postgresql+psycopg")
        return url


class Settings(DatabaseSettings):
    polling_health_file: Path | None = None
    telegram_bot_token: SecretStr
    telegram_proxy_url: str | None = None
    telegram_test_channel_id: int | None = Field(default=None, lt=0)
    telegram_personal_channels: bool = False
    telegram_publication_timeout_seconds: float = Field(default=15, gt=0, allow_inf_nan=False)
    telegram_publication_poll_seconds: float = Field(default=1, gt=0, allow_inf_nan=False)
    telegram_editor_ids: frozenset[int] = Field(min_length=1)
    openai_api_key: SecretStr
    openai_proxy_url: str | None = None
    openai_model: str = Field(default="gpt-6-luna", min_length=1)
    openai_timeout_seconds: float = Field(default=60, gt=0, allow_inf_nan=False)
    openai_context_tokens: int = Field(
        default=65_536,
        gt=0,
        validation_alias=AliasChoices("OPENAI_CONTEXT_TOKENS", "OPENAI_GROUNDED_CONTEXT_TOKENS"),
    )

    @model_validator(mode="after")
    def validate_publication_mode(self) -> "Settings":
        if self.telegram_personal_channels and self.telegram_test_channel_id is not None:
            raise ValueError("Для личных каналов оставь TELEGRAM_TEST_CHANNEL_ID пустым.")
        return self

    @field_validator("telegram_test_channel_id", mode="before")
    @classmethod
    def empty_test_channel(cls, value: str | int | None) -> str | int | None:
        return None if value == "" else value

    @field_validator("telegram_bot_token", "openai_api_key")
    @classmethod
    def validate_secret(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("укажи непустое значение")
        return value

    @field_validator("telegram_editor_ids")
    @classmethod
    def validate_editor_ids(cls, value: frozenset[int]) -> frozenset[int]:
        if any(editor_id <= 0 for editor_id in value):
            raise ValueError("укажи положительные Telegram ID редакторов")
        return value
