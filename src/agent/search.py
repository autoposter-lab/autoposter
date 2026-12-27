"""Веб-поиск по запросу агента и явные ограничения автора на источники."""

import re
from collections.abc import Callable

from openai import AsyncOpenAI, OpenAIError

LINK = re.compile(r'https?://[^\s<>"«»]+', re.IGNORECASE)
ONLY_FILES = re.compile(
    r"(?:^|[.!?,]\s*|\b(?:используй(?:те)?|учитывай|опирайся)\s+)только (?:эт\w+ |из |на |по )?"
    r"(?:отч[её]т\w*|файл\w*|документ(?!ац)\w*)",
    re.IGNORECASE,
)
NO_WEB = re.compile(
    r"\b(?:не (?:ищи|открывай|заходи|надо искать)|не используй(?:те)? (?:поиск|интернет|ссылк\w*)|"
    r"без (?:интернета|поиска|ссылок)|только (?:из |по )?архив\w*)",
    re.IGNORECASE,
)
ONLY_ARTICLE = re.compile(
    r"\bтолько (?:эт\w+ |по )?(?:стать\w*|страниц\w*|ссылк\w*)", re.IGNORECASE
)


def links(text: str) -> list[str]:
    return list(dict.fromkeys(url.rstrip(".,;:!?)]}") for url in LINK.findall(text)))


async def search(client: AsyncOpenAI, model: str, query: str, paid: Callable) -> list[str]:
    async with paid(model, "web") as usage:
        try:
            result = await client.responses.create(
                model=model,
                store=False,
                input=query,
                include=["web_search_call.action.sources"],
                max_tool_calls=1,
                tools=[{"type": "web_search"}],
                tool_choice="required",
            )
        except OpenAIError:
            raise ValueError(
                "Поиск недоступен. Пришлите ссылку или продолжите без поиска."
            ) from None
        if result.usage:
            usage.update(
                input_tokens=result.usage.input_tokens, output_tokens=result.usage.output_tokens
            )

    sources = [
        citation.url
        for message in result.output
        if message.type == "message"
        for part in message.content
        if part.type == "output_text"
        for citation in part.annotations
        if citation.type == "url_citation"
    ]
    # В ответе может быть список источников без сносок в тексте.
    for item in result.output:
        if item.type == "web_search_call" and item.action.type == "search":
            sources.extend(source.url for source in item.action.sources or [])
    if not sources:
        raise ValueError("Поиск не нашёл источников. Пришлите ссылку или продолжите без поиска.")
    return list(dict.fromkeys(sources))
