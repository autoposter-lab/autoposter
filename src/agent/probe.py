"""Ручная проверка API на вымышленном посте, без подключения данных пилота."""

import asyncio
import os

from openai import AsyncOpenAI, OpenAIError
from pydantic_ai import Agent, UsageLimits
from pydantic_ai.exceptions import AgentRunError, UserError
from pydantic_ai.models import Model
from pydantic_ai.models.openai import (
    OpenAIChatModel,
    OpenAIResponsesModel,
    OpenAIResponsesModelSettings,
)
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.providers.openai_compatible import OpenAICompatibleProvider


async def probe(client: AsyncOpenAI, model: str, *, compatible: bool) -> bool:
    backend: Model
    if compatible:
        backend = OpenAIChatModel(
            model, provider=OpenAICompatibleProvider("probe", openai_client=client)
        )
    else:
        backend = OpenAIResponsesModel(
            model,
            provider=OpenAIProvider(openai_client=client),
            settings=OpenAIResponsesModelSettings(openai_store=False),
        )
    agent = Agent(backend, retries=0)
    called = False

    @agent.tool_plain
    def latest_post() -> str:
        """Последний тестовый пост."""
        nonlocal called
        called = True
        return "Изучаем индексы B-tree."

    result = await agent.run(
        "Вызови latest_post и назови тип индекса в последнем посте.",
        usage_limits=UsageLimits(request_limit=2, tool_calls_limit=1),
    )
    return called and "b-tree" in result.output.lower()


async def main() -> None:
    url = os.getenv("PROBE_BASE_URL")
    if url and not url.startswith("https://"):
        raise SystemExit("Для второго API укажите адрес HTTPS.")
    try:
        async with AsyncOpenAI(
            api_key=os.environ["PROBE_KEY"],
            base_url=url or "https://api.openai.com/v1",
            max_retries=0,
            timeout=30,
        ) as client:
            success = await probe(client, os.environ["PROBE_MODEL"], compatible=bool(url))
    except (AgentRunError, OpenAIError, UserError):
        success = False
    if not success:
        raise SystemExit("Проверка генерации или вызова локального инструмента не пройдена.")
    print("Модель вызвала инструмент и назвала индекс.")


if __name__ == "__main__":
    asyncio.run(main())
