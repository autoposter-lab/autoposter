import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock

import httpx2
import pytest
from openai import AsyncOpenAI

from src.db import one, rows, run
from src.search import index, lookup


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


async def test_word_forms_period_and_owner(archive, monkeypatch):
    monkeypatch.setattr("src.search.settings.api_key", "")
    paid = AsyncMock(spec=[])
    result = await lookup(1, paid, query="индекс", start="2026-03-01", end="2026-03-01")
    assert [row["message_id"] for row in result["posts"]] == [1]
    result = await lookup(1, paid, query="индексу", start="2026-03-02")
    assert [row["message_id"] for row in result["posts"]] == [2]
    assert not (await lookup(1, paid, query="Лекция"))["posts"]
    assert not (await lookup(1, paid, "read", message_id=4))["posts"]


async def test_recent_and_read(archive):
    paid = AsyncMock(spec=[])
    posts = (await lookup(1, paid, "recent"))["posts"]
    assert [row["message_id"] for row in posts] == [3, 2, 1]
    assert posts[0]["text"] == "" and posts[0]["media"]
    assert posts[2]["url"] == "https://t.me/c/111/1"
    result = await lookup(2, paid, "read", message_id=4)
    assert result["posts"][0]["text"] == "Чужие индексы"
    paid.assert_not_called()


@pytest.fixture
def vectors(monkeypatch):
    requests = []
    calls = []

    async def respond(request):
        data = json.loads(request.content)
        requests.append(data["input"])
        outputs = [
            {"index": i, "object": "embedding", "embedding": [1.0] + [0.0] * 1535}
            for i in range(len(data["input"]))
        ]
        return httpx2.Response(
            200,
            json={
                "model": data["model"],
                "object": "list",
                "usage": {"prompt_tokens": 10, "total_tokens": 10},
                "data": outputs,
            },
        )

    def client(**kwargs):
        return AsyncOpenAI(
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)), **kwargs
        )

    @asynccontextmanager
    async def paid(model, kind):
        info: dict = {}
        calls.append((model, kind, info))
        yield info

    monkeypatch.setattr("src.search.AsyncOpenAI", client)
    monkeypatch.setattr("src.search.settings.api_key", "test")
    monkeypatch.setattr(
        "src.search.tiktoken.get_encoding",
        lambda encoding: Mock(encode_ordinary=lambda text: list(text.encode())),
    )
    return paid, requests, calls


async def test_index_versions_and_caption(archive, vectors):
    paid, requests, calls = vectors
    await index(1, paid)
    await index(1, paid)
    assert requests == [["С индексами поиск быстрее"], ["Индексы B-tree"]]
    assert calls[0][2] == {"input_tokens": 10, "output_tokens": 0}
    async with archive.begin() as c:
        await run(c, "UPDATE posts SET body='Подпись',version=version+1 WHERE message_id=3")
        await run(c, "UPDATE posts SET body=repeat('a',8192),version=version+1 WHERE message_id=2")
    await index(1, paid)
    assert len(requests) == 4
    assert [len(tokens) for tokens in requests[3]] == [8191, 1]
    async with archive.connect() as c:
        saved = await rows(c, "SELECT version,part FROM vectors ORDER BY post,part")
    assert [(row.version, row.part) for row in saved] == [(1, 0), (2, 0), (2, 1), (2, 0)]


async def test_edited_while_embedding(archive, monkeypatch):
    async def edit(text, paid):
        async with archive.begin() as c:
            await run(c, "UPDATE posts SET version=version+1 WHERE owner=1")
        return [[1.0] * 1536]

    monkeypatch.setattr("src.search.embed", edit)
    await index(1, AsyncMock())
    async with archive.connect() as c:
        assert not await rows(c, "SELECT * FROM vectors")


async def test_rank_fusion_and_semantic_match(archive, vectors, monkeypatch):
    paid, _, _ = vectors
    await index(1, paid)
    async with archive.begin() as c:
        await run(
            c,
            """INSERT INTO vectors (post,version,part,embedding)
                       SELECT post,version,1,embedding FROM vectors""",
        )
        await run(
            c,
            """UPDATE vectors SET embedding=CAST(:vector AS vector)
                       WHERE post IN (SELECT id FROM posts WHERE message_id=2)""",
            vector=json.dumps([0.0, 1.0] + [0.0] * 1534),
        )

    for query in ("B-tree", "Как мы ускорили выборку?"):
        result = await lookup(1, paid, query=query)
        assert [row["message_id"] for row in result["posts"]] == [1, 2]
        assert not result["incomplete"]

    async with archive.begin() as c:
        await run(c, "UPDATE posts SET version=version+1 WHERE message_id=1")
    paid.remaining = lambda: 2
    result = await lookup(1, paid, query="ускорили")
    assert result["incomplete"]
    assert [row["message_id"] for row in result["posts"]] == [2]

    monkeypatch.setattr("src.search.embed", AsyncMock(return_value=[]))
    result = await lookup(1, paid, query="B-tree")
    assert [row["message_id"] for row in result["posts"]] == [1]
    assert result["incomplete"]


async def test_index_only_on_search_with_budget(db, vectors):
    from test_archive import CHANNEL, post

    from src.archive import sent

    paid, requests, calls = vectors
    async with db.begin() as c:
        await run(
            c,
            """INSERT INTO users(id,started,channel,connected)
                    VALUES(1,true,:channel,to_timestamp(1600000000))""",
            channel=CHANNEL,
        )
        await sent(c, 1, post(42, "Первый"))
        await sent(c, 1, post(42, "Исправленный", 1700000001))
        await sent(c, 1, post(43, "Второй"))
    assert not calls and not requests
    paid.remaining = lambda: 3 - len(calls)
    result = await lookup(1, paid, query="Исправленный")
    assert result["incomplete"] and 42 in [row["message_id"] for row in result["posts"]]
    assert requests == [["Второй"], ["Исправленный"]]
    result = await lookup(1, paid, query="Второй")
    assert result["posts"][0]["message_id"] == 43
    assert len(requests) == 2


async def test_revocation_during_index_stops_new_calls(archive, vectors, monkeypatch):
    from src import search
    from src.usage import Meter

    async with archive.begin() as c:
        job = await one(
            c, """INSERT INTO imports(owner,state,attempt) VALUES(1,'working',1) RETURNING id"""
        )
    original = search.embed

    async def revoke_after_response(text, paid):
        result = await original(text, paid)
        async with archive.begin() as c:
            await run(c, "UPDATE users SET active=false WHERE id=1")
        return result

    monkeypatch.setattr(search, "embed", revoke_after_response)
    with pytest.raises(ValueError, match="Нет доступа"):
        await index(1, Meter(1, "import", job.id, 1))
    assert len(vectors[1]) == 1
    async with archive.connect() as c:
        assert not await rows(c, "SELECT * FROM vectors")
