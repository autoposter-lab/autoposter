"""Публичный поиск получает только тему из текущего задания."""

import re
from collections.abc import Callable

from openai import AsyncOpenAI, OpenAIError

LINK = re.compile(r'https?://[^\s<>"«»]+', re.IGNORECASE)
SEARCH = re.compile(
    r"\b(?:найди(?:те)?|ищи(?:те)?|поищи(?:те)?)\s+"
    r"(?:(?:в интернете|в сети|онлайн)\s+|(?=документаци\w*|публичн\w*|официальн\w*)|"
    r"(?=.+? (?:в интернете|в сети|онлайн)\b))",
    re.IGNORECASE,
)
ONLY_FILES = re.compile(
    r"(?:^|[.!?,]\s*|\b(?:используй(?:те)?|учитывай|опирайся)\s+)только (?:эт\w+ |из |на |по )?"
    r"(?:отч[её]т\w*|файл\w*|документ\w*)",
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
PRIVATE = re.compile(
    r"\b(?:эт\w*|мо[еёийюя]\w*|наш\w*|вс[её]|отч[её]т\w*|файл\w*|из него|проект\w*|"
    r"архив\w*|парол\w*|токен\w*|ключ\w*|secret|password|token)\b|[@=/:]",
    re.IGNORECASE,
)


def links(text: str) -> list[str]:
    return list(dict.fromkeys(url.rstrip(".,;:!?)]}") for url in LINK.findall(text)))


def public_topic(prompt: str) -> str | None:
    if ONLY_FILES.search(prompt) or NO_WEB.search(prompt) or ONLY_ARTICLE.search(prompt):
        return None
    match = SEARCH.search(prompt)
    if not match:
        return None
    topic = re.split(
        r"[\n,;!?]|\.\s| (?:и (?:сравни|сопоставь|подготовь|напиши|объясни)|в интернете|в сети|онлайн)\b",
        prompt[match.end() :],
        maxsplit=1,
        flags=re.IGNORECASE,
    )[0].strip(" .«»")
    if not topic or PRIVATE.search(topic) or len(topic) > 180:
        raise ValueError("Уточните, какую тему можно искать публично в интернете.")
    return topic


async def search(client: AsyncOpenAI, model: str, topic: str, paid: Callable) -> list[str]:
    async with paid(model, "web") as usage:
        try:
            result = await client.responses.create(
                model=model,
                store=False,
                input=topic,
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
    if not sources:
        raise ValueError("Поиск не нашёл источников. Пришлите ссылку или продолжите без поиска.")
    return list(dict.fromkeys(sources))
