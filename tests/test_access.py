from unittest.mock import AsyncMock

from test_chat import event

from src.chat import receive
from src.config import settings
from src.db import one, run


async def access(bot, action):
    await receive(bot, event(1, action))
    req = bot.send_message.call_args.kwargs["reply_markup"].keyboard[0][0].request_users.request_id
    await receive(bot, event(1, users_shared={"request_id": req, "users": [{"user_id": 2}]}))
    await receive(bot, event(1, button=f"access:{req}"))


async def test_revoke(db, monkeypatch):
    bot = AsyncMock()
    monkeypatch.setattr(settings, "admins", [1])
    await access(bot, "/grant_access")
    await receive(bot, event(2, "/start"))
    await receive(bot, event(2, "Секрет"))
    async with db.begin() as c:
        await run(
            c,
            """INSERT INTO releases(dialog,version,channel,document)
            SELECT id,0,-1,'{}' FROM dialogs WHERE owner=2""",
        )
    await access(bot, "/revoke_access")
    await receive(bot, event(2, "/users"))
    assert bot.send_message.call_args.args[1] == "Нет доступа"
    await access(bot, "/grant_access")
    await receive(bot, event(1, "/users"))
    assert "Секрет" not in bot.send_message.call_args.args[1]
    async with db.connect() as c:
        for table in ["jobs", "releases"]:
            assert (await one(c, f"SELECT state FROM {table}"))["state"] == "cancelled"


async def test_reset(db, monkeypatch):
    from src.jobs import process

    bot = AsyncMock()
    monkeypatch.setattr(settings, "admins", [1])
    await access(bot, "/grant_access")
    await receive(bot, event(2, "/start"))
    await receive(bot, event(2, "Вопрос"))
    async with db.begin() as c:
        job = await one(c, "SELECT * FROM jobs")
        await run(c, "INSERT INTO expenses(owner,cost,model) VALUES(2,1.5,'test')")
    for choice in [1, 0]:
        await receive(bot, event(2, "/reset"))
        button = bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard[0][choice]
        await receive(bot, event(2, button=button.callback_data))
    await process(bot, job["id"])
    await receive(bot, event(2, "/start"))
    assert bot.send_message.call_args.args[1] == "Нет доступа"
    await access(bot, "/grant_access")
    async with db.connect() as c:
        assert not await one(c, "SELECT * FROM jobs")
        assert not (await one(c, "SELECT started FROM users WHERE id=2"))["started"]
        assert await one(
            c,
            "SELECT cost FROM expenses WHERE owner IS NULL AND model IS NULL AND cost=1.5 LIMIT 1",
        )


async def test_reset_removes_objects_and_invalidates_paid_call(db, monkeypatch):
    import pytest
    from cryptography.fernet import Fernet
    from moto import mock_aws

    from src.access import erase
    from src.files import put, storage
    from src.usage import Meter

    monkeypatch.setattr(settings, "file_key", Fernet.generate_key().decode())
    with mock_aws():
        storage().create_bucket(Bucket=settings.bucket)
        put("old", b"old")
        async with db.begin() as c:
            await run(c, "INSERT INTO users(id,started) VALUES(99,true)")
            d = await one(c, "INSERT INTO dialogs(owner,thread) VALUES(99,0) RETURNING id")
            await run(
                c,
                "INSERT INTO materials(dialog,name,mime,object_key) VALUES(:d,'old','text/plain','old')",
                d=d["id"],
            )
            job = await one(
                c,
                "INSERT INTO jobs(dialog,prompt,state) VALUES(:d,'text','working') RETURNING id",
                d=d["id"],
            )
        paid = Meter(99, "generate", job["id"], 0)
        async with paid("test", "text") as usage:
            async with db.begin() as c:
                await erase(c, 99)
                await run(c, "INSERT INTO users(id,started) VALUES(99,true)")
            usage.update(input_tokens=42, cost=1)
        assert storage().list_objects_v2(Bucket=settings.bucket)["KeyCount"] == 0
        with pytest.raises(ValueError, match="отменено"):
            async with paid("test", "text"):
                pytest.fail("Повтор запроса после сброса")
        async with db.connect() as c:
            expense = await one(c, "SELECT * FROM expenses")
            assert (
                expense["cost"] == 1
                and expense["owner"] is None
                and expense["input_tokens"] is None
            )
