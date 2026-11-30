import asyncio
import os
import time
from unittest.mock import AsyncMock

import pytest
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.methods import GetMe, GetUpdates
from sqlalchemy.exc import OperationalError

from src.health import polling_is_healthy, track_polling
from src.main import run_generation


async def test_polling_health_requires_a_recent_successful_get_updates(tmp_path):
    marker = tmp_path / "polling"
    marker.touch()
    session = AiohttpSession()
    track_polling(session, marker)
    assert not polling_is_healthy(marker)

    make_request = AsyncMock(side_effect=[None, TimeoutError, []])
    request = session.middleware.wrap_middlewares(make_request)
    await request(None, GetMe())
    with pytest.raises(TimeoutError):
        await request(None, GetUpdates())
    assert not polling_is_healthy(marker)

    assert await request(None, GetUpdates()) == []
    assert polling_is_healthy(marker)
    stale = time.time() - 120
    os.utime(marker, (stale, stale))
    assert not polling_is_healthy(marker)


async def test_generation_worker_recovers_after_temporary_database_failure(monkeypatch):
    worker = AsyncMock()
    repository = AsyncMock()
    worker.run.side_effect = [
        OperationalError(None, None, OSError("database unavailable")),
        asyncio.CancelledError,
    ]
    delay = AsyncMock()
    monkeypatch.setattr("src.main.asyncio.sleep", delay)

    with pytest.raises(asyncio.CancelledError):
        await run_generation(worker, repository)

    assert repository.interrupt_running.await_count == 2
    assert worker.run.await_count == 2
    delay.assert_awaited_once()
