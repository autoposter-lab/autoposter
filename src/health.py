from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from src.settings import DatabaseSettings

if TYPE_CHECKING:
    from aiogram.client.session.base import BaseSession


def track_polling(session: BaseSession, marker: Path) -> None:
    from aiogram.methods import GetUpdates

    marker.unlink(missing_ok=True)

    @session.middleware
    async def record_success(make_request, bot, method):
        response = await make_request(bot, method)
        if isinstance(method, GetUpdates):
            marker.touch()
        return response


def polling_is_healthy(marker: Path) -> bool:
    try:
        return time.time() - marker.stat().st_mtime < 90
    except FileNotFoundError:
        return False


async def check_database() -> None:
    engine = create_async_engine(DatabaseSettings().database_url, hide_parameters=True)
    try:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
    finally:
        await engine.dispose()


def main() -> None:
    marker = Path(os.environ["POLLING_HEALTH_FILE"])
    if not polling_is_healthy(marker):
        raise SystemExit("Telegram polling is not ready.")
    try:
        asyncio.run(check_database())
    except Exception:
        raise SystemExit("PostgreSQL is not reachable.") from None


if __name__ == "__main__":
    main()
