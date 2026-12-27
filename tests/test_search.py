from unittest.mock import AsyncMock

import pytest

from src.db import run
from src.search import lookup


@pytest.fixture
async def archive(db):
    async with db.begin() as c:
        await run(
            c,
            """INSERT INTO users(id,started,channel) VALUES
            (1,true,-100111),(2,true,-100111)""",
        )
        await run(
            c,
            """INSERT INTO posts(owner,channel,message_id,published,edited,body,links,media) VALUES
            (1,-100111,1,'2026-03-01 10:00+00',now(),'Индексы B-tree','[]',false),
            (1,-100111,2,'2026-03-01 21:00+00',now(),'С индексами поиск быстрее','[]',false),
            (1,-100111,3,'2026-03-02 07:00+00',now(),'','[]',true),
            (2,-100111,4,'2026-03-01 10:30+00',now(),'Чужие индексы','[]',false)""",
        )
    return db


async def test_word_forms_period_and_owner(archive):
    paid = AsyncMock()
    result = await lookup(1, paid, query="индекс", start="2026-03-01", end="2026-03-01")
    assert [row["message_id"] for row in result["posts"]] == [1]
    result = await lookup(1, paid, query="индексу", start="2026-03-02")
    assert [row["message_id"] for row in result["posts"]] == [2]
    assert not (await lookup(1, paid, query="Лекция"))["posts"]
    assert not (await lookup(1, paid, "read", message_id=4))["posts"]


async def test_recent_and_read(archive):
    paid = AsyncMock()
    posts = (await lookup(1, paid, "recent"))["posts"]
    assert [row["message_id"] for row in posts] == [3, 2, 1]
    assert posts[0]["text"] == "" and posts[0]["media"]
    assert posts[2]["url"] == "https://t.me/c/111/1"
    result = await lookup(2, paid, "read", message_id=4)
    assert result["posts"][0]["text"] == "Чужие индексы"
    paid.assert_not_called()
