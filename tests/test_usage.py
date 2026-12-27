from unittest.mock import AsyncMock

import pytest
from test_chat import event

from src.chat import receive
from src.config import settings
from src.db import one, run
from src.usage import Meter, limited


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
    paid = Meter(10, "generate", job["id"], 0)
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


async def test_limit_exceptions(db, monkeypatch):
    from src.usage import LIMIT

    monkeypatch.setattr(settings, "admins", [10, 20])
    bot = AsyncMock()
    bot.send_message.return_value.message_id = 15
    for i in [10, 20]:
        await receive(bot, event(i, "/start"))
    async with db.begin() as c:
        await run(c, "INSERT INTO expenses(owner,cost) VALUES(10,1)")
        await run(c, "INSERT INTO dialogs(owner,thread,document) VALUES(10,0,'{}')")
        r = await one(
            c,
            """INSERT INTO releases(dialog,version,channel,document,due)
            SELECT id,0,-1,'{}',now()+interval '1 hour' FROM dialogs WHERE owner=10 RETURNING id""",
        )
    monkeypatch.setattr(settings, "limit", 1)
    await receive(bot, event(10, "Вопрос"))
    assert bot.send_message.call_args.args[1] == LIMIT
    bot.send_message.reset_mock()
    await receive(bot, event(20, "Вопрос"))
    bot.send_message.assert_not_awaited()
    async with db.connect() as c:
        assert await one(
            c, "SELECT j.id FROM jobs j JOIN dialogs d ON d.id=j.dialog WHERE owner=20"
        )
    await receive(bot, event(10, button=f"stop:{r['id']}"))
    async with db.connect() as c:
        assert (await one(c, "SELECT state FROM releases"))["state"] == "cancelled"
    await receive(bot, event(10, "/reset"))
    assert "Удалить" in bot.send_message.call_args.args[1]
