import os

import pytest
from alembic import command
from alembic.config import Config

os.environ["AP_API_KEY"] = ""
os.environ["AP_TOKEN"] = ""
os.environ["PYDANTIC_AI_NO_VERSION_CHECK"] = "1"
os.environ["PYDANTIC_AI_NO_BANNER"] = "1"
url = os.getenv("TEST_DATABASE_URL", "")
if url:
    if not url.endswith("_test"):
        raise RuntimeError("Укажите отдельную базу с суффиксом _test")
    os.environ["AP_DATABASE_URL"] = url


@pytest.fixture
async def db():
    if not url:
        pytest.skip("Требуется TEST_DATABASE_URL")
    from src.config import settings
    from src.db import engine, run

    if settings.database_url != url:
        raise RuntimeError("Нужна тестовая база")
    command.upgrade(Config("alembic.ini"), "head")
    async with engine.begin() as c:
        await run(c, "TRUNCATE users, updates, expenses, procrastinate_jobs CASCADE")
    yield engine
    await engine.dispose()
