"""Два авторских поста. Публикация вручную, затем явный запрос редакции в чате."""

from datetime import timedelta
from time import time
from unittest.mock import AsyncMock
from uuid import uuid4

import test_publishing
from aiogram.types import Message
from httpx import ASGITransport, AsyncClient
from test_api import TOKEN, signed
from test_chat import event
from test_publishing import select

from src import agent, publishing
from src.cards import paragraph
from src.chat import receive
from src.config import settings
from src.db import one, rows
from src.jobs import process
from src.main import app

bot = test_publishing.bot


async def press(bot, thread, label):
    markup = bot.send_rich_message.await_args.kwargs["reply_markup"]
    button = next(b for row in markup.inline_keyboard for b in row if b.text == label)
    await receive(bot, event(1, thread=thread, button=button.callback_data))


async def pending(db):
    async with db.connect() as c:
        return await one(c, "SELECT id,due FROM releases WHERE state='pending'")


async def deliver(bot, release, message_id):
    bot.send_rich_message.return_value = Message.model_validate(
        {
            "message_id": message_id,
            "date": int(time()) + 10,
            "chat": {"type": "channel", "id": -1000000000015},
        }
    )
    await publishing.deliver(bot, release["id"])


async def test_manual_flow(db, bot, monkeypatch):
    monkeypatch.setattr(settings, "token", TOKEN)
    monkeypatch.setattr(settings, "admins", [1])
    monkeypatch.setattr(settings, "url", "https://test")
    monkeypatch.setattr(settings, "username", "test_bot")
    monkeypatch.setattr(app.state, "bot", bot)
    generate = AsyncMock(return_value=agent.Draft(paragraph("Новая редакция"), ""))
    monkeypatch.setattr(agent, "generate", generate)
    bot.create_forum_topic.return_value.message_thread_id = 20

    await receive(bot, event(1, "/start"))
    await receive(bot, event(1, "/post", 10))
    await receive(bot, event(1, "Первый текст", 10))
    async with db.begin() as c:
        first = await one(c, "SELECT id FROM dialogs WHERE thread=10")
        await select(c, bot, first["id"])

    await receive(bot, event(1, thread=10, button=f"publish:{first['id']}:1"))
    await press(bot, 10, "Сейчас")
    await deliver(bot, await pending(db), 100)

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="https://test",
        headers={"Authorization": signed()},
    ) as client:
        second = (
            await client.post(
                "/api/posts",
                json={"document": paragraph("Второй текст"), "request_id": str(uuid4())},
            )
        ).json()
        publish = f"publish:{second['id']}:1"
        await receive(bot, event(1, thread=20, button=publish))
        await press(bot, 20, "Запланировать")
        markup = bot.send_message.await_args.kwargs["reply_markup"]
        token = markup.inline_keyboard[0][0].web_app.url.split("calendar=")[1]
        calendar = "/api/calendar/" + token
        assert (await client.get(calendar)).json()["title"] == "Второй текст"
        tomorrow = publishing.local(publishing.now() + timedelta(days=1))
        choice = {"time": tomorrow.strftime(publishing.ISO_FORMAT)}
        assert (await client.post(calendar, json=choice)).status_code == 200
        assert not await pending(db)
        await press(bot, 20, "Подтвердить")
        old = await pending(db)
        assert (await client.post(f"/api/releases/{old['id']}/cancel")).status_code == 200

        await receive(bot, event(1, thread=20, button=publish))
        await press(bot, 20, "Запланировать")
        later = tomorrow + timedelta(hours=1)
        await receive(bot, event(1, later.strftime(publishing.CHAT_FORMAT), 20))
        await press(bot, 20, "Подтвердить")
        current = await pending(db)
        assert current["due"] > old["due"]
        # Оба задания проходят через тот же обработчик после наступления нового срока.
        monkeypatch.setattr(publishing, "now", lambda: current["due"])
        await deliver(bot, old, 101)
        await deliver(bot, current, 102)
        published = (await client.get("/api/posts?status=published")).json()
        assert {p["title"] for p in published} == {"Первый текст", "Второй текст"}

    sent = [
        call.kwargs["rich_message"]
        for call in bot.send_rich_message.await_args_list
        if call.kwargs["chat_id"] < 0
    ]
    assert [content.blocks[0].text for content in sent] == [["Первый текст"], ["Второй текст"]]
    generate.assert_not_called()
    async with db.connect() as c:
        assert not await rows(c, "SELECT id FROM jobs")
        assert not await rows(c, "SELECT id FROM imports")
        assert not await rows(c, "SELECT * FROM expenses")

    for request in ("Измени вступление", "Сократи вывод"):
        await receive(bot, event(1, request, 10))
        async with db.connect() as c:
            job = await one(c, "SELECT id FROM jobs WHERE state='queued'")
        await process(bot, job["id"])
        if request == "Измени вступление":
            assert generate.await_args_list[0].kwargs["document"] == paragraph("Первый текст")
            generate.side_effect = ValueError("Агент недоступен.")
    assert bot.send_message.await_args.args[1] == "Агент недоступен."
    async with db.connect() as c:
        updated = await one(c, "SELECT document FROM dialogs WHERE thread=10")
        assert updated["document"] == paragraph("Новая редакция")
