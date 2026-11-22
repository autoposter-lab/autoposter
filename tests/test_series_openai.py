import json
import logging
from contextlib import asynccontextmanager
from dataclasses import replace

import httpx
import pytest
from openai import AsyncOpenAI
from test_grounding_openai import CANDIDATE, REPORT
from test_grounding_openai import REQUEST as GROUNDED_REQUEST
from test_openai import model_response, output_text

from src.application.models import GenerationError, GenerationResult
from src.application.series_models import SeriesContext, SeriesHistoryPost, SeriesProfile
from src.integrations.llm import openai
from src.integrations.llm.grounded import WRITER_PROMPT_VERSION, OpenAIGrounding


FREE_REQUEST = replace(GROUNDED_REQUEST, materials=None)
PROFILE = SeriesProfile(
    theme="Сады в городе", audience="Садоводы", rules="Давать применимые советы."
)
FIRST = SeriesContext(
    profile=PROFILE, number=1, angle="Выбор места", contribution="Как оценить участок"
)
HISTORY = [
    {
        "number": 1,
        "version_id": 81,
        "topic": "Участок",
        "angle": "Выбор места",
        "text": "Первая строка.\n\nПоследняя строка первого текста.",
    },
    {
        "number": 2,
        "version_id": 14,
        "topic": "Семена",
        "angle": "Проращивание",
        "text": "Второй текст целиком.\nСемена всходят.",
    },
]
THIRD = SeriesContext(
    profile=PROFILE,
    number=3,
    angle="Уход за участком",
    contribution="Как составить график ухода",
    history=tuple(SeriesHistoryPost(**post) for post in HISTORY),
)
TASK = {
    "topic": "Городские сады",
    "audience": "Садоводы",
    "min_chars": 10,
    "max_chars": 100,
    "language": "ru",
}
SERIES_TASK = {
    "profile": {
        "theme": "Сады в городе",
        "audience": "Садоводы",
        "rules": "Давать применимые советы.",
    },
    "number": 3,
    "angle": "Уход за участком",
    "contribution": "Как составить график ухода",
}


@asynccontextmanager
async def sdk_client(*replies):
    requests = []

    async def send(request: httpx.Request) -> httpx.Response:
        assert request.url == "http://openai.test/v1/responses"
        requests.append(json.loads(request.content))
        payload = model_response(output_text(json.dumps(replies[len(requests) - 1])))
        payload["usage"] = {
            "input_tokens": 61,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens": 27,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": 88,
        }
        return httpx.Response(200, json=payload)

    async with AsyncOpenAI(
        api_key="test-key",
        base_url="http://openai.test/v1",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(send), trust_env=False),
    ) as client:
        yield client, requests


async def test_free_series_sends_current_assignment_and_full_history_in_plan_order():
    async with sdk_client({"text": CANDIDATE["text"]}) as (client, requests):
        result = await openai.OpenAIDraftGenerator(client, "pilot-model").generate(
            FREE_REQUEST, previous_text="Текст на доработку", series=THIRD
        )

    assert result == GenerationResult(CANDIDATE["text"], "pilot-model-snapshot", 61, 27)
    body, = requests
    assert json.loads(body["input"]) == {
        "task": {**TASK, "previous_text": "Текст на доработку"},
        "series": SERIES_TASK,
        "history": HISTORY,
    }
    assert openai.SERIES_PROMPT_VERSION in body["instructions"]
    assert HISTORY[0]["text"] not in body["instructions"]
    assert body["max_output_tokens"] > 0


async def test_grounded_series_uses_history_only_in_writer_and_logs_combined_version(caplog):
    with caplog.at_level(logging.INFO, logger="src.integrations.llm.grounded"):
        async with sdk_client(CANDIDATE, REPORT) as (client, requests):
            grounding = OpenAIGrounding(client, "pilot-model")
            candidate = await grounding.write(GROUNDED_REQUEST, series=THIRD)
            await grounding.verify(GROUNDED_REQUEST, candidate.text)

    writer, verifier = requests
    materials = GROUNDED_REQUEST.materials.model_dump(mode="json")
    assert json.loads(writer["input"]) == {
        "task": TASK, "materials": materials, "series": SERIES_TASK, "history": HISTORY,
    }
    assert json.loads(verifier["input"]) == {
        "task": TASK, "materials": materials, "draft": CANDIDATE["text"],
    }
    assert openai.SERIES_PROMPT_VERSION in writer["instructions"]
    assert openai.SERIES_PROMPT_VERSION not in verifier["instructions"]
    writer_log, _ = caplog.messages
    assert WRITER_PROMPT_VERSION in writer_log
    assert openai.SERIES_PROMPT_VERSION in writer_log
    assert "latency_ms=" in writer_log
    assert "input_tokens=61 output_tokens=27" in writer_log


async def test_first_series_position_sends_profile_and_assignment_without_history():
    async with sdk_client({"text": CANDIDATE["text"]}, CANDIDATE) as (client, requests):
        await openai.OpenAIDraftGenerator(client, "pilot-model").generate(FREE_REQUEST, series=FIRST)
        await OpenAIGrounding(client, "pilot-model").write(GROUNDED_REQUEST, series=FIRST)

    for request in requests:
        payload = json.loads(request["input"])
        assert "history" not in payload
        assert payload["task"] == TASK
        assert payload["series"] == {
            "profile": SERIES_TASK["profile"],
            "number": 1,
            "angle": "Выбор места",
            "contribution": "Как оценить участок",
        }


@pytest.mark.parametrize("grounded", [False, True])
async def test_series_rejects_full_history_that_exceeds_budget_without_request(grounded):
    context_tokens = 20000
    history = SeriesHistoryPost(
        number=1, version_id=81, topic="Участок", angle="Выбор места", text="Я" * 8000
    )
    series = SeriesContext(
        profile=PROFILE, number=2, angle="Уход за участком",
        contribution="Как составить график ухода", history=(history,)
    )
    async with sdk_client() as (client, requests):
        if grounded:
            generate = OpenAIGrounding(client, "pilot-model", context_tokens=context_tokens).write
            request = GROUNDED_REQUEST
        else:
            generate = openai.OpenAIDraftGenerator(
                client, "pilot-model", context_tokens=context_tokens
            ).generate
            request = FREE_REQUEST

        with pytest.raises(GenerationError, match=r"серии.*контекст.*модели"):
            await generate(request, series=series)

    assert requests == []
