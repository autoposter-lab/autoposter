from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from .config import settings

engine = create_async_engine(settings.database_url, pool_pre_ping=True, hide_parameters=True)


async def run(c: AsyncConnection, sql: str, **params: Any):
    return await c.execute(text(sql), params)


async def one(c: AsyncConnection, sql: str, **params: Any) -> Any:
    return (await run(c, sql, **params)).mappings().one_or_none()


async def rows(c: AsyncConnection, sql: str, **params: Any):
    return (await run(c, sql, **params)).mappings().all()
