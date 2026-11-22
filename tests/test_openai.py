import json
from contextlib import asynccontextmanager

import httpx
import pytest
from openai import AsyncOpenAI

from src.application.models import DraftRequest, GenerationError, GenerationResult
from src.integrations.llm.openai import PROMPT_VERSION, OpenAIDraftGenerator


REQUEST = DraftRequest("Городские сады", "Начинающие садоводы", 20, 100)
DRAFT = "Сад можно начать с одного контейнера."
PRIVATE_TEXT = "Содержимое ответа провайдера"


def output_text(text: str) -> dict:
    return {"type": "output_text", "text": text, "annotations": []}


def model_response(*content: dict, status: str = "completed") -> dict:
    return {
        "id": "resp_test",
        "object": "response",
        "created_at": 1,
        "status": status,
        "model": "pilot-model-snapshot",
        "output": [{
            "type": "message",
            "id": "msg_test",
            "status": status,
            "role": "assistant",
            "content": list(content),
        }] if content else [],
    }


@asynccontextmanager
async def mock_client(payload: dict, *, status_code: int = 200, timeout: bool = False):
    requests = []

    def send(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if timeout:
            raise httpx.ReadTimeout(PRIVATE_TEXT, request=request)
        return httpx.Response(status_code, json=payload)

    async with AsyncOpenAI(
        api_key="test-key",
        base_url="http://openai.test/v1",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(send), trust_env=False),
    ) as client:
        yield OpenAIDraftGenerator(client, "pilot-model"), requests


async def test_generates_once_with_strict_schema_and_returns_metrics():
    payload = model_response(output_text(json.dumps({"text": DRAFT})))
    payload["usage"] = {
        "input_tokens": 60,
        "input_tokens_details": {"cached_tokens": 0},
        "output_tokens": 20,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": 80,
    }

    async with mock_client(payload) as (generator, requests):
        result = await generator.generate(REQUEST)

    assert result == GenerationResult(DRAFT, "pilot-model-snapshot", 60, 20)
    assert len(requests) == 1
    assert requests[0].method == "POST"
    assert requests[0].url.path == "/v1/responses"
    body = json.loads(requests[0].content)
    assert body["model"] == "pilot-model"
    assert body["store"] is False
    assert not body.get("tools")
    assert PROMPT_VERSION
    assert REQUEST.topic not in body["instructions"]
    assert REQUEST.audience not in body["instructions"]
    assert json.loads(body["input"]) == {
        "topic": REQUEST.topic,
        "audience": REQUEST.audience,
        "language": "ru",
        "min_chars": 20,
        "max_chars": 100,
    }
    response_format = body["text"]["format"]
    assert response_format["type"] == "json_schema"
    assert response_format["strict"] is True
    assert response_format["schema"]["required"] == ["text"]
    assert response_format["schema"]["properties"]["text"]["type"] == "string"
    assert response_format["schema"]["additionalProperties"] is False


async def test_revision_sends_previous_text_and_original_length():
    previous_text = "Привет!"
    payload = model_response(output_text(json.dumps({"text": DRAFT})))
    payload.pop("model")

    async with mock_client(payload) as (generator, requests):
        result = await generator.generate(REQUEST, previous_text=previous_text)

    assert result == GenerationResult(DRAFT, "pilot-model")
    assert len(requests) == 1
    body = json.loads(requests[0].content)
    assert previous_text not in body["instructions"]
    assert json.loads(body["input"]) == {
        "topic": REQUEST.topic,
        "audience": REQUEST.audience,
        "language": "ru",
        "min_chars": 20,
        "max_chars": 100,
        "previous_text": previous_text,
    }


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        (model_response({"type": "refusal", "refusal": PRIVATE_TEXT}), "отказалась"),
        (model_response(output_text(json.dumps({"text": " \n"}))), "пустой"),
        (model_response(output_text(json.dumps({"text": DRAFT})), status="incomplete"), "не завершила"),
        (model_response(status="failed"), "ошибк"),
        (model_response(output_text(json.dumps({"draft": PRIVATE_TEXT}))), "не удалось прочитать"),
    ],
)
async def test_rejects_unusable_response(payload, reason):
    async with mock_client(payload) as (generator, requests):
        with pytest.raises(GenerationError) as error:
            await generator.generate(REQUEST)

    assert reason in str(error.value).lower()
    assert PRIVATE_TEXT not in str(error.value)
    assert len(requests) == 1


@pytest.mark.parametrize(("timeout", "reason"), [(True, "время ожидания"), (False, "ошибк")])
async def test_handles_provider_failure_safely(timeout, reason):
    payload = {"error": {"message": PRIVATE_TEXT, "type": "server_error"}}
    async with mock_client(payload, status_code=500, timeout=timeout) as (generator, requests):
        with pytest.raises(GenerationError) as error:
            await generator.generate(REQUEST)

    assert reason in str(error.value).lower()
    assert PRIVATE_TEXT not in str(error.value)
    assert len(requests) == 1
