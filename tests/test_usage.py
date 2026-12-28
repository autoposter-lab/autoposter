from unittest.mock import AsyncMock

import pytest
from openai.types.responses import Response, ResponseUsage
from pydantic_ai.messages import ModelResponse
from pydantic_ai.usage import RequestUsage
from test_chat import event

from src.agent.metering import record_openai_usage, record_usage
from src.chat import receive
from src.config import settings
from src.db import one, run
from src.usage import Meter, limited, request_cost


@pytest.mark.parametrize(
    "tokens,operation,expected",
    [
        (272_000, "text", 0.0202),
        (272_001, "text", 0.0394002),
        (272_001, "web", 0.0494002),
    ],
)
def test_luna_prices(monkeypatch, tokens, operation, expected):
    monkeypatch.setattr(settings, "prices", {"gpt-6-luna": (0.1, 0.5, 0.01)})
    usage: dict = {}
    response = Response.model_construct(
        usage=ResponseUsage.model_validate(
            {
                "input_tokens": tokens,
                "input_tokens_details": {"cached_tokens": 120_000, "cache_write_tokens": 72_000},
                "output_tokens": 4_000,
                "output_tokens_details": {"reasoning_tokens": 500},
                "total_tokens": tokens + 4_000,
            }
        )
    )
    record_openai_usage(usage, response)
    assert request_cost("gpt-6-luna", operation, usage) == pytest.approx(expected)


def test_missing_usage(monkeypatch):
    monkeypatch.setattr(settings, "prices", {"gpt-6-luna": (0.1, 0.5, 0.01)})
    usage: dict = {}
    record_usage(usage, ModelResponse(parts=[], usage=RequestUsage(unmeasured_requests=1)))
    record_openai_usage(usage, Response.model_construct(usage=None))
    assert usage == {}
    assert request_cost("gpt-6-luna", "web", usage) is None


def test_model_usage_without_manual_prices(monkeypatch):
    monkeypatch.setattr(settings, "prices", {})
    response = ModelResponse(
        parts=[],
        model_name="gpt-6-luna",
        provider_name="openai",
        usage=RequestUsage(
            input_tokens=2_000, cache_read_tokens=1_000, cache_write_tokens=400, output_tokens=100
        ),
    )
    usage: dict = {}
    record_usage(usage, response)
    assert usage["cache_read_tokens"] == 1_000
    assert usage["cache_write_tokens"] == 400
    assert request_cost("gpt-6-luna", "text", usage) == pytest.approx(0.00017)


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
        usage.update(
            input_tokens=500000,
            output_tokens=250000,
            cache_read_tokens=2048,
            cache_write_tokens=512,
        )
    async with paid("test", "text"):
        pass
    async with db.connect() as c:
        assert not await limited(c, 10)
        row = await one(c, "SELECT sum(cost) total,count(*) n FROM expenses WHERE owner=10")
        assert row["total"] == 1 and row["n"] == 2
        row = await one(c, "SELECT * FROM expenses WHERE owner=10 AND cost IS NOT NULL")
        assert row["cache_read_tokens"] == 2048 and row["cache_write_tokens"] == 512
    bot = AsyncMock()
    await receive(bot, event(10, "/users"))
    text = bot.send_message.call_args.args[1]
    assert "неполные" in text and "Секрет" not in text
    assert "вход 500000 токенов · из кэша 0.4%" in text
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
