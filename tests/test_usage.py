from unittest.mock import AsyncMock
import pytest
from src.usage import meter, limited
from src.config import settings
from src.db import one, run
from src.chat import receive
from test_chat import event


async def test_usage(db, monkeypatch):
    monkeypatch.setattr(settings, "prices", {"test": [1, 2]})
    monkeypatch.setattr(settings, "admins", [10])
    async with db.begin() as c:
        await run(c, "INSERT INTO users(id,started) VALUES(10,true),(20,true)")
        d = await one(c, "INSERT INTO dialogs(owner,thread) VALUES(10,0) RETURNING id")
        job = await one(
            c,
            """INSERT INTO jobs(dialog,prompt,state) VALUES(:d,'Секрет','working') RETURNING id""",
            d=d["id"],
        )
    paid = meter(10, "generate", job["id"], 0)
    async with paid("test", "text") as usage:
        usage.update(input_tokens=500000, output_tokens=250000)
    async with paid("test", "text"):
        pass
    async with db.connect() as c:
        assert not await limited(c, 10)
        row = await one(c, "SELECT sum(cost) total,count(*) n FROM expenses WHERE owner=10")
        assert row["total"] == 1 and row["n"] == 2
    bot = AsyncMock()
    await receive(bot, event(10, "/users"))
    text = bot.send_message.call_args.args[1]
    assert "неполные" in text and "Секрет" not in text
    monkeypatch.setattr(settings, "limit", 1)
    with pytest.raises(ValueError, match="Лимит"):
        async with paid("test", "text"):
            pytest.fail("Запрос после исчерпания лимита")
    async with db.begin() as c:
        assert await limited(c, 10)
        assert not await limited(c, 20)
        await run(
            c, "UPDATE expenses SET started=date_trunc('day',now(),'UTC')-interval '1 second'"
        )
        assert not await limited(c, 10)
