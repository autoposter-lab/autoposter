import pytest

from src.db import one, run
from src.queue import enqueue


async def test_atomic(db):
    async with db.begin() as c:
        await run(c, "INSERT INTO users(id) VALUES (9)")
        d = await one(c, "INSERT INTO dialogs(owner,thread) VALUES(9,0) RETURNING id")

    async def insert(c):
        j = await one(
            c, "INSERT INTO jobs(dialog,prompt) VALUES(:d,'тест') RETURNING id", d=d["id"]
        )
        return await enqueue(c, "generate", j["id"], dialog=d["id"])

    with pytest.raises(RuntimeError):
        async with db.begin() as c:
            rolled = await insert(c)
            raise RuntimeError
    async with db.begin() as c:
        assert not await one(c, "SELECT id FROM procrastinate_jobs WHERE id=:id", id=rolled)
        assert not await one(c, "SELECT id FROM jobs")
        queued = await insert(c)
    async with db.begin() as c:
        assert await one(c, "SELECT id FROM jobs")
        assert await one(c, "SELECT id FROM procrastinate_jobs WHERE id=:id", id=queued)


async def test_paid_interruption(db):
    from unittest.mock import AsyncMock

    from src.jobs import process
    from src.usage import meter

    async with db.begin() as c:
        await run(c, "INSERT INTO users(id,started) VALUES(91,true)")
        d = await one(c, "INSERT INTO dialogs(owner,thread) VALUES(91,0) RETURNING id")
        j = await one(
            c,
            "INSERT INTO jobs(dialog,prompt,state) VALUES(:d,'тест','working') RETURNING id",
            d=d["id"],
        )
    paid = meter(91, "generate", j["id"], 0)
    with pytest.raises(TimeoutError):
        async with paid("test", "text"):
            raise TimeoutError
    bot = AsyncMock()
    await process(bot, j["id"])
    await process(bot, j["id"])
    assert bot.send_message.await_count == 1
    async with db.connect() as c:
        assert (await one(c, "SELECT count(*) n FROM expenses WHERE owner=91"))["n"] == 1


async def test_worker_order_and_recovery(db, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    from test_chat import event

    from src import agent, main
    from src.chat import receive
    from src.config import settings
    from src.db import rows
    from src.queue import queue

    bot = AsyncMock()
    monkeypatch.setattr(main, "bot", bot)
    monkeypatch.setattr(settings, "admins", [15])
    from procrastinate.worker import Worker

    worker = Worker(
        queue, concurrency=3, install_signal_handlers=False, fetch_job_polling_interval=0.1
    )
    other = asyncio.Event()
    calls = []

    async def generate(prompt, **kwargs):
        calls.append(prompt)
        if prompt == "Первая":
            await asyncio.wait_for(other.wait(), 5)
        if prompt == "Отдельная":
            other.set()
        if prompt == "Вторая":
            worker.stop()
        return agent.Message(text=prompt + " готово")

    monkeypatch.setattr(agent, "generate", generate)
    await receive(bot, event(15, "/start"))
    for text, thread in [("Первая", 1), ("Вторая", 1), ("Отдельная", 2)]:
        await receive(bot, event(15, text, thread))
    async with db.begin() as c:
        await run(c, "UPDATE jobs SET state='working',attempt=1 WHERE prompt='Первая'")
    async with queue.open_async():
        await asyncio.wait_for(worker.run(), 10)
    assert sorted(calls) == sorted(["Первая", "Вторая", "Отдельная"])
    assert calls[-1] == "Вторая"
    async with db.connect() as c:
        jobs = await rows(c, "SELECT * FROM jobs ORDER BY id")
        assert all(j["state"] == "done" for j in jobs)
        assert jobs[0]["attempt"] == 2
