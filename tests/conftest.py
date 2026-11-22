import os
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from src.repository.postgres import PostgresDraftRepository


@pytest_asyncio.fixture
async def repository():
    database_url = os.getenv("TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("TEST_DATABASE_URL is required for PostgreSQL integration tests")

    url = make_url(database_url).set(drivername="postgresql+psycopg")
    schema = f"test_{uuid4().hex}"
    admin_engine = create_async_engine(url)
    engine = create_async_engine(url, connect_args={"options": f"-c search_path={schema}"})
    root = Path(__file__).resolve().parents[1]
    config = Config(root / "alembic.ini")

    def migrate(connection):
        config.attributes["connection"] = connection
        command.upgrade(config, "head")

    try:
        async with admin_engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        async with engine.begin() as connection:
            await connection.run_sync(migrate)
        yield PostgresDraftRepository(engine), engine
    finally:
        await engine.dispose()
        try:
            async with admin_engine.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        finally:
            await admin_engine.dispose()
