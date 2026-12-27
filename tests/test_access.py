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
