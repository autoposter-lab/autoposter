import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from aiogram.types import Message, Update

from src.archive import clear, inspect, process_import, sent, start_import, status
from src.chat import receive
from src.db import one, rows, run

CHANNEL = -1000000000015


def sample():
    return {"name": "Пример", **json.loads(Path("tools/probe/example.json").read_text())}


async def author(c, owner=1):
    return await one(c, "INSERT INTO users(id,started) VALUES(:o,true) RETURNING *", o=owner)


async def load(c, user, data):
    await start_import(c, user, json.dumps(data).encode())
    return (await one(c, "SELECT max(id) i FROM imports"))["i"]


async def test_inspect(db):
    async with db.begin() as c:
        u = await author(c)
        assert inspect(json.dumps(sample()).encode(), u) == "Пример"
        for raw in (b"{", b'{"chats":{}}', b"[]"):
            with pytest.raises(ValueError):
                inspect(raw, u)
        await load(c, u, {**sample(), "messages": []})
        assert (await one(c, "SELECT channel FROM users"))["channel"] is None
        assert (await status(c, 1))["saved"] == 0


async def test_import(db):
    data = sample()
    data["messages"].extend(
        [{"type": "service"}, {**data["messages"][0], "forwarded_from": "other"}]
    )
    async with db.begin() as c:
        job = await load(c, await author(c), data)
    await process_import(job)
    async with db.begin() as c:
        u = await one(c, "SELECT * FROM users")
        assert u["channel"] == CHANNEL
        with pytest.raises(ValueError):
            await load(c, u, {**data, "id": 18})
        result = await status(c, 1)
        assert result["count"] == 3 and result["skipped"] == 2
        records = await rows(c, "SELECT * FROM posts ORDER BY message_id")
        assert records[1]["media"] and not records[1]["body"]
        assert records[2]["body"] == "Рост\nТест B"
        job = await load(c, u, data)
        await clear(c, u)
    await process_import(job)
    async with db.connect() as c:
        assert (await status(c, 1))["count"] == 0


def post(mid, text, edit=0):
    return Message.model_validate(
        {
            "message_id": mid,
            "chat": {"type": "channel", "id": CHANNEL},
            "date": 1700000000,
            "text": text,
            "edit_date": edit or None,
        }
    )


async def test_archive_events(db, monkeypatch):
    from src import publishing

    monkeypatch.setattr(publishing, "rights", AsyncMock())
    bot = AsyncMock()
    async with db.begin() as c:
        await author(c)
        await author(c, 2)
        await run(c, "UPDATE users SET channel=:ch", ch=CHANNEL)
        await run(c, "UPDATE users SET connected=to_timestamp(1600000000) WHERE id=1")
        await sent(c, 1, post(7, "Свой"))
    for event, text, edit in [
        (1, "Первый", 0),
        (4, "Новый", 1700000001),
        (3, "Старый", 1700000001),
        (1, "Первый", 0),
    ]:
        key = "edited_channel_post" if edit else "channel_post"
        await receive(bot, Update(update_id=event, **{key: post(1, text, edit)}))
    bot.send_message.assert_not_called()
    async with db.begin() as c:
        data = sample()
        data["messages"][0]["edited_unixtime"] = "1700000001"
        user = await one(c, "SELECT * FROM users WHERE id=1")
        job = await load(c, user, data)
    await process_import(job)
    async with db.begin() as c:
        assert (await status(c, 1))["count"] == 4
        assert (await status(c, 2))["count"] == 0
        assert (await one(c, "SELECT body FROM posts WHERE message_id=1"))["body"] == "Новый"
        await clear(c, user)
        await sent(c, 1, post(1, "Старая запись", 1700000005))
        assert not await rows(c, "SELECT * FROM posts")


async def test_reimport_rich_after_delivery(db):
    data = sample()
    original = data["messages"][2]
    async with db.begin() as c:
        await author(c)
        await run(c, "UPDATE users SET channel=:ch,connected=to_timestamp(1600000000)", ch=CHANNEL)
        user = await one(c, "SELECT * FROM users")
        message = Message.model_validate(
            {
                "message_id": original["id"],
                "chat": {"type": "channel", "id": CHANNEL},
                "date": int(original["date_unixtime"]),
                "rich_message": {
                    "blocks": [
                        {"type": "paragraph", "text": "Рост"},
                        {"type": "paragraph", "text": ["Тест ", {"type": "bold", "text": "B"}]},
                    ]
                },
            }
        )
        await sent(c, 1, message)
        await load(c, user, data)
        assert (await status(c, 1))["count"] == 1
        job = await one(c, "SELECT id FROM imports")
    await process_import(job["id"])
    async with db.connect() as c:
        assert (await status(c, 1))["count"] == 3
        assert (await one(c, "SELECT body FROM posts WHERE message_id=3"))["body"] == "Рост\nТест B"


def test_nested_blocks_and_inline_fragments():
    from src.archive import parse

    item = parse(
        {
            "id": 1,
            "date": 1700000000,
            "rich_message": {
                "blocks": [
                    {
                        "items": [
                            {
                                "blocks": [
                                    {"text": ["Post", {"type": "bold", "text": "greSQL"}]},
                                    {"text": "Redis"},
                                ]
                            },
                            {"blocks": [{"text": "SQLite"}]},
                        ]
                    },
                    {"rows": [{"cells": [{"text": "A"}, {"text": "B"}]}]},
                ]
            },
        }
    )
    assert item["body"] == "PostgreSQL\nRedis\nSQLite\nA\nB"
