from unittest.mock import AsyncMock
from itertools import count
from aiogram.types import Update
from fastapi.testclient import TestClient
from src.config import settings
from src.chat import receive
from src.main import app
from src.db import one

ids = count(1)


def event(owner, text="", thread=0, button="", **fields):
    ident = next(ids)
    sender = dict(id=owner, first_name="Автор", is_bot=False)
    message = {
        "message_id": ident,
        "date": 1770000000,
        "chat": {"type": "private", "id": owner},
        "from": sender,
        "message_thread_id": thread,
        "text": text,
        **fields,
    }
    if button:
        return Update.model_validate(
            {
                "update_id": ident,
                "callback_query": {
                    "id": str(ident),
                    "from": sender,
                    "message": message,
                    "data": button,
                    "chat_instance": "test",
                },
            }
        )
    return Update.model_validate({"update_id": ident, "message": message})


def test_fake():
    assert TestClient(app).post("/telegram", json={}).status_code == 403


async def test_grant(db, monkeypatch):
    bot = AsyncMock()
    monkeypatch.setattr(settings, "admins", [1])
    msg = event(2, "/start")
    await receive(bot, msg)
    await receive(bot, msg)
    await receive(bot, event(1, "/grant_access", chat={"id": 1, "type": "group"}))
    bot.send_message.assert_awaited_once_with(2, "Нет доступа")
    for _ in range(2):
        await receive(bot, event(1, "/grant_access"))
        key = bot.send_message.call_args.kwargs["reply_markup"].keyboard[0][0]
        request = key.request_users.request_id
        await receive(bot, event(1, users_shared=dict(request_id=request, users=[dict(user_id=2)])))
        await receive(bot, event(1, button=f"access:{request}"))
    await receive(bot, event(2, "/grant_access"))
    assert bot.send_message.call_args.args == (2, "Нет доступа")
    async with db.connect() as c:
        assert (await one(c, "SELECT count(*) n FROM users"))["n"] == 2


async def test_consent(db, monkeypatch):
    bot = AsyncMock()
    monkeypatch.setattr(settings, "admins", [1])
    await receive(bot, event(1, "Задание"))
    assert "OpenAI" in bot.send_message.call_args.args[1]
    await receive(bot, event(1, "/start"))
    assert "О чём" in bot.send_message.call_args.args[1]
    await receive(bot, event(1, "/help"))
    assert "/new" in bot.send_message.call_args.args[1]


async def test_topics(db, monkeypatch):
    from types import SimpleNamespace

    bot = AsyncMock()
    monkeypatch.setattr(settings, "admins", [1])
    await receive(bot, event(1, "/start"))
    bot.create_forum_topic.side_effect = [SimpleNamespace(message_thread_id=i) for i in [3, 4]] + [
        TimeoutError()
    ]
    for thread in (3, 4):
        await receive(bot, event(1, "/new"))
        assert bot.send_message.call_args.kwargs["message_thread_id"] == thread
    await receive(bot, event(1, "/new"))
    assert "Не удалось" in bot.send_message.call_args.args[1]
