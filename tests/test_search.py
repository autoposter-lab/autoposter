import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock

import httpx2
import pytest
from openai import AsyncOpenAI

from src.db import one, rows, run
from src.search import BATCH_SIZE, InvalidQuery, index, lookup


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
    assert requests == [["С индексами поиск быстрее", "Индексы B-tree"]]
    assert calls[0][2] == {"input_tokens": 10, "output_tokens": 0}
    async with archive.begin() as c:
        await run(c, "UPDATE posts SET body='Подпись',version=version+1 WHERE message_id=3")
        await run(c, "UPDATE posts SET body=repeat('a',8192),version=version+1 WHERE message_id=2")
    await index(1, paid)
    assert len(requests) == 3
    assert [len(tokens) for tokens in requests[2]] == [8191, 1]
    async with archive.connect() as c:
        saved = await rows(c, "SELECT version,part FROM vectors ORDER BY post,part")
    assert [(row.version, row.part) for row in saved] == [(1, 0), (2, 0), (2, 1), (2, 0)]


async def test_edited_while_embedding(archive, monkeypatch):
    async def edit(text, paid, **kwargs):
        async with archive.begin() as c:
            await run(c, "UPDATE posts SET version=version+1 WHERE owner=1")
        return [[1.0] * 1536 for _ in text]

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
    result = await lookup(1, paid, query="ускорили")
    assert not result["incomplete"]
    assert [row["message_id"] for row in result["posts"]] == [1, 2]

    monkeypatch.setattr("src.search.embed", AsyncMock(return_value=[]))
    result = await lookup(1, paid, query="B-tree")
    assert [row["message_id"] for row in result["posts"]] == [1]
    assert result["incomplete"]


async def test_index_only_on_search(db, vectors):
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
    result = await lookup(1, paid, query="Исправленный")
    assert not result["incomplete"] and 42 in [row["message_id"] for row in result["posts"]]
    assert requests == [["Второй", "Исправленный"], ["Исправленный"]]
    result = await lookup(1, paid, query="Второй")
    assert result["posts"][0]["message_id"] == 43
    assert len(requests) == 3


async def test_revocation_during_index_stops_new_calls(archive, vectors, monkeypatch):
    from src import search
    from src.usage import Meter

    async with archive.begin() as c:
        job = await one(
            c, """INSERT INTO imports(owner,state,attempt) VALUES(1,'working',1) RETURNING id"""
        )
    original = search.embed

    async def revoke_after_response(text, paid, **kwargs):
        result = await original(text, paid, **kwargs)
        async with archive.begin() as c:
            await run(c, "UPDATE users SET active=false WHERE id=1")
        return result

    monkeypatch.setattr(search, "embed", revoke_after_response)
    with pytest.raises(ValueError, match="Нет доступа"):
        await index(1, Meter(1, "import", job.id, 1))
    assert len(vectors[1]) == 1
    async with archive.connect() as c:
        assert not await rows(c, "SELECT * FROM vectors")


async def test_failed_update_keeps_semantic_matches(archive, vectors, monkeypatch):
    from src import search

    paid, requests, _ = vectors
    await index(1, paid)
    async with archive.begin() as c:
        await run(c, "UPDATE posts SET version=version+1 WHERE message_id=2")

    original = search.embed

    async def fail_update(text, paid, **kwargs):
        if text == "ускорение":
            return await original(text, paid, **kwargs)
        return []

    monkeypatch.setattr(search, "embed", fail_update)
    result = await lookup(1, paid, query="ускорение")
    assert result["incomplete"]
    assert [row["message_id"] for row in result["posts"]] == [1]
    assert requests[-1] == ["ускорение"]


async def test_search_during_import_uses_ready_vectors(archive, vectors):
    paid, requests, _ = vectors
    await index(1, paid)
    async with archive.begin() as c:
        await run(c, "UPDATE posts SET version=version+1 WHERE message_id=2")
        await run(c, "INSERT INTO imports(owner,state) VALUES (1,'working')")

    requests.clear()
    result = await lookup(1, paid, query="ускорение")
    assert requests == [["ускорение"]]
    assert result["incomplete"]
    assert [row["message_id"] for row in result["posts"]] == [1]


async def test_clear_during_search_stops_sending_posts(archive, vectors, monkeypatch):
    from src import search
    from src.archive import clear

    paid, requests, _ = vectors
    async with archive.begin() as c:
        await run(c, "UPDATE posts SET body=repeat('a',8192) WHERE message_id=2")
    original = search.embed

    async def clear_after_response(text, paid, **kwargs):
        result = await original(text, paid, **kwargs)
        async with archive.begin() as c:
            await clear(c, {"id": 1})
        return result

    monkeypatch.setattr(search, "embed", clear_after_response)
    result = await lookup(1, paid, query="ускорение")
    assert len(requests) == 1
    assert not result["posts"]


@pytest.mark.parametrize(
    "arguments",
    [
        {"query": ""},
        {"action": "missing"},
        {"action": "read", "message_id": 2**63},
        {"action": "recent", "start": "2026-02-31"},
        {"query": "запрос", "start": "2026-02-01", "end": "2026-01-01"},
    ],
)
async def test_invalid_query(arguments):
    with pytest.raises(InvalidQuery):
        await lookup(1, AsyncMock(), **arguments)


async def test_search_and_import_do_not_embed_twice(archive, vectors, monkeypatch):
    from src.archive import process_import

    paid, requests, _ = vectors
    started, resume, importing = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def start_index(owner, paid):
        importing.set()
        await index(owner, paid)

    monkeypatch.setattr("src.search.index", start_index)

    @asynccontextmanager
    async def pause(model, kind):
        started.set()
        await resume.wait()
        async with paid(model, kind) as usage:
            yield usage

    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        first = tasks.create_task(lookup(1, pause, query="поиск"))
        await started.wait()
        concurrent = await lookup(1, paid, query="поиск")
        assert concurrent["incomplete"] and concurrent["posts"]
        async with archive.begin() as c:
            job = await one(c, "INSERT INTO imports(owner) VALUES (1) RETURNING id")
        tasks.create_task(process_import(job.id))
        await importing.wait()
        resume.set()

    assert not first.result()["incomplete"]
    assert requests == [["С индексами поиск быстрее", "Индексы B-tree"], ["поиск"]]


async def test_budget_checked_for_every_batch(archive, vectors, monkeypatch):
    from src.usage import LIMIT, Meter

    monkeypatch.setattr("src.usage.settings.limit", 0.000001)
    monkeypatch.setattr("src.usage.settings.prices", {"text-embedding-3-small": (1.0, 0.0)})
    async with archive.begin() as c:
        job = await one(
            c, "INSERT INTO imports(owner,state,attempt) VALUES(1,'working',1) RETURNING id"
        )
        await run(
            c,
            """INSERT INTO posts(owner,channel,message_id,published,edited,body,links,media)
            SELECT 1,-100111,100+i,now(),now(),'Запись '||i,'[]',false
            FROM generate_series(1,:size) i""",
            size=BATCH_SIZE,
        )

    with pytest.raises(ValueError, match=LIMIT) as error:
        await index(1, Meter(1, "import", job.id, 1))
    assert not isinstance(error.value, InvalidQuery)
    assert [len(batch) for batch in vectors[1]] == [BATCH_SIZE]
    async with archive.connect() as c:
        assert len(await rows(c, "SELECT post FROM vectors")) == BATCH_SIZE


async def test_clear_while_waiting_for_payment_check(archive, vectors):
    from src.archive import clear

    paid, requests, calls = vectors

    @asynccontextmanager
    async def clear_before_send(model, kind):
        async with archive.begin() as c:
            await clear(c, {"id": 1})
        async with paid(model, kind) as usage:
            yield usage

    result = await lookup(1, clear_before_send, query="ускорение")
    assert not result["posts"]
    assert not requests
    assert calls[0][2] == {"input_tokens": 0, "output_tokens": 0, "cost": 0}
