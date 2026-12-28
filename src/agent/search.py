"""Веб-поиск по запросу агента и извлечение URL."""

import re
from collections.abc import Callable

from openai import AsyncOpenAI

from .metering import record_openai_usage

LINK = re.compile(r'https?://[^\s<>"«»]+', re.IGNORECASE)


def _trim_url(url: str, known: set[str] | None) -> str:
    # В адресе статьи скобки могут быть частью названия, а снаружи обрамлять ссылку.
    brackets = {")": "(", "]": "[", "}": "{"}
    extra = {end: url.count(end) - url.count(start) for end, start in brackets.items()}
    end = len(url)
    while end:
        # Знак в конце адреса вроде /wiki/Yahoo! может быть частью точной ссылки.
        if known and url[:end] in known:
            break
        char = url[end - 1]
        if extra.get(char, 0) > 0:
            extra[char] -= 1
        elif char not in ".,;:!?":
            break
        end -= 1
    return url[:end]


def links(text: str, known: set[str] | None = None) -> list[str]:
    return list(dict.fromkeys(_trim_url(url, known) for url in LINK.findall(text)))


async def search(client: AsyncOpenAI, model: str, query: str, paid: Callable) -> list[str]:
    async with paid(model, "web") as usage:
        result = await client.responses.create(
            model=model,
            store=False,
            input=query,
            include=["web_search_call.action.sources"],
            max_tool_calls=1,
            tools=[{"type": "web_search"}],
            tool_choice="required",
        )
        record_openai_usage(usage, result)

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
    return list(dict.fromkeys(sources))
