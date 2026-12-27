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
