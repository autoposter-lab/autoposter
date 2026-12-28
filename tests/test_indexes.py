"""Приёмочный пример с B-tree. Внешние сервисы заменены, приложение и PostgreSQL настоящие."""

import asyncio
from io import BytesIO
from time import time

import pymupdf
import pytest
import test_agent
import test_publishing
import test_search
from aiogram.types import Message, Update
from cryptography.fernet import Fernet
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, AsyncHTTPTransport, Response
from moto import mock_aws
from PIL import Image, ImageDraw
from test_agent import response, tool
from test_api import TOKEN, signed
from test_archive import CHANNEL, load, sample
from test_chat import event

from src.api import router
from src.archive import process_import
from src.cards import paragraph
from src.chat import receive
from src.config import settings
from src.db import one
from src.files import storage
from src.jobs import process
from src.publishing import deliver
from src.search import lookup

URL = "https://93.184.216.34/doc"
bot = test_publishing.bot
api = test_agent.api
vectors = test_search.vectors


def materials():
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((50, 50), "PRIVATE: 10 ms")
        report = pdf.tobytes()
    files = {"report.pdf": BytesIO(report)}
    for number in (1, 2):
        image = Image.new("RGB", (120, 80), "white")
        ImageDraw.Draw(image).line((10, 20, 110, number * 30), fill="black")
        data = BytesIO()
        image.save(data, format="PNG")
        data.seek(0)
        files[f"graph{number}.png"] = data
    return files


async def grant(bot):
    await receive(bot, event(1, "/grant_access"))
    key = bot.send_message.call_args.kwargs["reply_markup"].keyboard[0][0]
    request = key.request_users.request_id
    await receive(bot, event(1, users_shared={"request_id": request, "users": [{"user_id": 2}]}))
    await receive(bot, event(1, button=f"access:{request}"))
    for owner in (1, 2):
        await receive(bot, event(owner, "/start"))


async def edit(bot):
    app = FastAPI()
    app.include_router(router)
    app.state.bot = bot
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="https://test",
        headers={"Authorization": signed(2)},
    ) as client:
        post = (await client.get("/api/posts")).json()[0]
        path = f"/api/posts/{post['id']}"
        assert (await client.get(path, headers={"Authorization": signed(1)})).status_code == 404
        post = (await client.get(path)).json()
        images = [
            {"type": "attachmentImage", "attrs": {"attachmentId": f["id"]}}
            for f in post["files"]
            if f["image"]
        ]
        assert len(images) == 2
        document = post["document"]
        document["content"][:1] = paragraph("B-tree для начинающих")["content"] + images
        result = await client.put(
            path, json={"version": 1, "document": document, "attachment_id": None}
        )
        assert result.json()["version"] == 2
        return post["id"]


async def next_job(db, bot):
    async with db.connect() as c:
        job = await one(c, "SELECT id FROM jobs WHERE state='queued'")
    await process(bot, job.id)
    async with db.connect() as c:
        result = await one(c, "SELECT state FROM jobs WHERE id=:id", id=job.id)
    assert result.state == "done", bot.send_message.await_args


def telegram_message(view):
    rich = {
        "blocks": [
            {"type": "paragraph", "text": b.text}
            if b.type == "paragraph"
            else {
                "type": "photo",
                "photo": [
                    {
                        "file_id": b.photo.media.filename,
                        "file_unique_id": b.photo.media.filename,
                        "width": 120,
                        "height": 80,
                    }
                ],
            }
            for b in view["rich_message"].blocks
        ]
    }
    message = Message.model_validate(
        {
            "message_id": 77,
            "date": int(time()) + 10,
            "chat": {"type": "channel", "id": CHANNEL},
            "rich_message": rich,
        }
    )
    return message


def check_visible_blocks(content):
    blocks = content.blocks
    assert [b.type for b in blocks] == [
        "paragraph",
        "photo",
        "paragraph",
        "photo",
        "paragraph",
    ]
    assert [b.photo.media.filename for b in blocks[1::2]] == ["graph1.png", "graph2.png"]
    assert [b.text for b in blocks[::2]] == [
        ["B-tree для начинающих"],
        ["Запись данных за 10 мс"],
        ["Вывод"],
    ]
    assert "PRIVATE" not in str(content) and URL not in str(content)


@pytest.mark.parametrize("crash", [False, True])
async def test_indexes(db, bot, monkeypatch, api, vectors, crash):
    monkeypatch.setattr(settings, "admins", [1])
    monkeypatch.setattr(settings, "token", TOKEN)
    monkeypatch.setattr(settings, "file_key", Fernet.generate_key().decode())
    bot.create_forum_topic.return_value.message_thread_id = 7
    await grant(bot)
    history = sample()
    history["messages"][0]["text"] = "Что такое B-tree"
    async with db.begin() as c:
        user = await one(c, "SELECT * FROM users WHERE id=2")
        job = await load(c, user, history)
    await process_import(job)

    _, replies, requests, _ = api
    visits = []

    async def request_page(transport, request):
        visits.append(request)
        return Response(200, headers={"content-type": "text/plain"}, text="B-tree reference")

    monkeypatch.setattr(AsyncHTTPTransport, "handle_async_request", request_page)
    await receive(bot, event(2, "/new"))
    await receive(bot, event(2, URL, 7))
    with mock_aws():
        storage().create_bucket(Bucket=settings.bucket)
        for name, data in materials().items():
            bot.download.return_value = data
            await receive(
                bot,
                event(
                    2,
                    thread=7,
                    document={"file_id": name, "file_unique_id": name, "file_name": name},
                ),
            )
        assert not requests and not visits
        async with db.connect() as c:
            report = await one(c, "SELECT id FROM materials WHERE name='report.pdf'")

        await receive(
            bot,
            event(2, "Найди мой пост про B-tree. Напиши продолжение по документации и отчёту", 7),
        )
        replies.extend(
            [
                response(tool("posts", action="search", query="B-tree")),
                response(tool("page", url=URL)),
                response(tool("read_file", file_id=report.id)),
                response(
                    tool(
                        "draft",
                        blocks=["Начало", "Запись данных за 10 мс", "Длинный вывод"],
                        text="Документация " + URL,
                    )
                ),
            ]
        )

        async def other_author():
            await receive(bot, event(1, "/post", 7))
            await receive(bot, event(1, "Другой автор", 7))

        await asyncio.gather(next_job(db, bot), other_author())
        context = str(requests[-1]["input"]).replace("<b>", "").replace("</b>", "")
        for expected in ["PRIVATE", "Что такое B-tree", "B-tree reference"]:
            assert expected in context
        assert "Другой автор" not in context
        assert len(visits) == 1 and visits[0].url.path == "/doc" and not visits[0].url.query
        dialog = await edit(bot)
        await receive(
            bot, event(2, "Перенеси второй график под абзац про запись данных и сократи вывод", 7)
        )
        replies.append(response(tool("draft", blocks=[1, 2, 4, 3, "Вывод"])))
        await next_job(db, bot)

        await receive(bot, event(2, thread=7, button=f"publish:{dialog}:3"))
        request = bot.send_message.await_args.kwargs["reply_markup"].keyboard[0][0].request_chat
        await receive(
            bot,
            event(2, thread=7, chat_shared={"request_id": request.request_id, "chat_id": CHANNEL}),
        )
        view = bot.send_rich_message.await_args.kwargs
        await receive(
            bot, event(2, thread=7, button=view["reply_markup"].inline_keyboard[0][0].callback_data)
        )
        async with db.connect() as c:
            release = (await one(c, "SELECT id FROM releases")).id
        message = telegram_message(view)
        if crash:
            bot.send_rich_message.side_effect = asyncio.CancelledError
            with pytest.raises(asyncio.CancelledError):
                await deliver(bot, release)
        else:
            bot.send_rich_message.return_value = message
            await deliver(bot, release)
        await deliver(bot, release)
        assert bot.send_rich_message.await_count == 2
        sent = bot.send_rich_message.await_args.kwargs
        assert sent["chat_id"] == CHANNEL
        check_visible_blocks(view["rich_message"])
        check_visible_blocks(sent["rich_message"])

        async with db.connect() as c:
            saved = await one(c, "SELECT body FROM posts WHERE message_id=77")
            assert (saved is None) == crash

        await receive(bot, Update(update_id=999999, channel_post=message))
        history["messages"].append(
            {
                "type": "message",
                "id": 77,
                "date_unixtime": str(int(message.date.timestamp())),
                "rich_message": message.rich_message.model_dump(mode="json", exclude_none=True),
            }
        )
        async with db.begin() as c:
            user = await one(c, "SELECT * FROM users WHERE id=2")
            job = await load(c, user, history)
        await process_import(job)

        async with db.connect() as c:
            state = (await one(c, "SELECT state FROM releases")).state
            assert state == ("unknown" if crash else "sent")
            assert (await one(c, "SELECT count(*) n FROM posts WHERE owner=2")).n == 4
        paid, _, _ = vectors
        found = (await lookup(2, paid, query="Запись"))["posts"]
        assert [p["message_id"] for p in found].count(77) == 1
        published = (await lookup(2, paid, "read", message_id=77))["posts"][0]
        assert published["text"] == "B-tree для начинающих\nЗапись данных за 10 мс\nВывод"
        assert published["media"] and not published["links"]
        assert not (await lookup(1, paid, "read", message_id=77))["posts"]
