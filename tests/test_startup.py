import asyncio
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import OperationalError

from src.main import run_generation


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
