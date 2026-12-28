import json

import httpx2
import pytest
from openai import AsyncOpenAI
from test_agent import response, tool

from src.agent.probe import probe


@pytest.mark.parametrize("compatible", [True, False])
async def test_probe(compatible):
    requests = []

    async def respond(request):
        requests.append(json.loads(request.content))
        if compatible:
            assert request.url.path == "/v1/chat/completions"
            if len(requests) == 1:
                output: dict = {
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "latest_post", "arguments": "{}"},
                        }
                    ]
                }
            else:
                output = {"content": "B-tree"}
            return httpx2.Response(
                200,
                json={
                    "model": "demo",
                    "id": "chatcmpl-demo",
                    "object": "chat.completion",
                    "created": 1760000000,
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", **output},
                            "finish_reason": "tool_calls" if len(requests) == 1 else "stop",
                        }
                    ],
                },
            )
        assert request.url.path == "/v1/responses"
        if len(requests) == 1:
            return response(tool("latest_post"))
        return response(
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "B-tree", "annotations": []}],
            }
        )

    async with AsyncOpenAI(
        api_key="test",
        base_url="https://example.org/v1",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    ) as client:
        assert await probe(client, "demo" if compatible else "gpt-4.1-mini", compatible=compatible)
    assert len(requests) == 2
    assert "B-tree" not in str(requests[0])
    assert "B-tree" in str(requests[1])
