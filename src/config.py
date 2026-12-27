from pydantic import PositiveInt
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="AP_")
    database_url: str = "postgresql+psycopg://postgres:local@localhost:5432/mvp"
    token: str = ""
    webhook_secret: str = ""
    admins: list[int] = []
    url: str = ""
    username: str = ""
    auth_age: int = 3600
    timezone: str = "Europe/Moscow"
    contact: str = ""
    retention: str = ""
    api_key: str = ""
    model: str = "gpt-4.1-mini"
    image_model: str = "gpt-4.1-mini"
    timeout: int = 90
    max_calls: int = 8
    compact_tokens: PositiveInt = 200_000
    limit: float | None = None
    prices: dict[str, tuple[float, float] | tuple[float, float, float]] = {}
    file_limit: int = 10_000_000
    export_limit: int = 30_000_000
    bucket: str = "materials"
    endpoint: str = ""
    s3_user: str = ""
    s3_secret: str = ""
    file_key: str = ""


settings = Settings()
