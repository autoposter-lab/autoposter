"""Поиск в архиве канала. Границы периода включают оба дня по времени приложения."""

import asyncio
import json
from collections.abc import Callable
from datetime import date
from typing import Any
from zoneinfo import ZoneInfo

import tiktoken
from openai import AsyncOpenAI, OpenAIError

from .config import settings
from .db import engine, one, rows, run

SCOPE = """
    FROM posts p JOIN users u ON u.id=p.owner AND u.channel=p.channel
    WHERE p.owner=:owner AND u.active AND u.started
    AND (CAST(:start AS date) IS NULL OR p.published >= CAST(:start AS timestamp) AT TIME ZONE :tz)
    AND (CAST(:end AS date) IS NULL OR p.published < CAST(CAST(:end AS date)+1 AS timestamp) AT TIME ZONE :tz)
"""
FIELDS = "p.message_id, p.channel, p.published, p.media, p.links"


def format_post(row: Any) -> dict:
    channel = str(row.channel)
    link = f"https://t.me/c/{channel[4:]}/{row.message_id}" if channel.startswith("-100") else None
    return {
        "message_id": row.message_id,
        "date": row.published.astimezone(ZoneInfo(settings.timezone)).isoformat(),
        "url": link,
        "links": row.links,
        "text": row.body,
        "media": row.media,
    }


async def lookup(
    owner: int,
    paid: Callable,
    action: str = "search",
    query: str = "",
    message_id: int = 0,
    start: str | None = None,
    end: str | None = None,
) -> dict:
    try:
        params: dict = {
            "owner": owner,
            "start": date.fromisoformat(start) if start else None,
            "end": date.fromisoformat(end) if end else None,
            "tz": settings.timezone,
        }
    except ValueError:
        raise ValueError("Для поиска укажите даты в формате ГГГГ-ММ-ДД.") from None

    if action == "recent":
        sql = f"SELECT {FIELDS}, left(p.body,500) AS body {SCOPE} ORDER BY p.published DESC,p.message_id DESC LIMIT 10"
    elif action == "read":
        sql = f"SELECT {FIELDS}, p.body {SCOPE} AND p.message_id=:message_id"
        params["message_id"] = message_id
    elif action == "search" and query.strip():
        sql = f"""
        SELECT {FIELDS}, ts_headline('russian',p.body,plainto_tsquery('russian',:query)) AS body
        {SCOPE} AND to_tsvector('russian',p.body) @@ plainto_tsquery('russian',:query)
        ORDER BY ts_rank(to_tsvector('russian',p.body),plainto_tsquery('russian',:query)) DESC,
                 p.published DESC, p.message_id DESC LIMIT 10
        """
        params["query"] = query
    else:
        raise ValueError("Уточните запрос для поиска по архиву.")

    async with engine.connect() as c:
        matches = await rows(c, sql, **params)
    return {"posts": [format_post(row) for row in matches]}


MODEL = "text-embedding-3-small"
MAX_TOKENS = 8191


def split_input(text: str) -> list[str] | list[list[int]]:
    # Токен содержит минимум один байт. Короткие посты отправляем целиком без словаря.
    if len(text.encode()) <= MAX_TOKENS:
        return [text]
    tokens = tiktoken.get_encoding("cl100k_base").encode_ordinary(text)
    return [tokens[i : i + MAX_TOKENS] for i in range(0, len(tokens), MAX_TOKENS)]


async def embed(text: str, paid: Callable) -> list[list[float]]:
    if not settings.api_key:
        return []
    parts = await asyncio.to_thread(split_input, text)
    async with AsyncOpenAI(
        api_key=settings.api_key,
        base_url="https://api.openai.com/v1",
        max_retries=0,
        timeout=float(settings.timeout),
    ) as client:
        try:
            async with paid(MODEL, "embedding") as usage:
                result = await client.embeddings.create(input=parts, model=MODEL)
                if result.usage:
                    usage.update(input_tokens=result.usage.prompt_tokens, output_tokens=0)
        except OpenAIError:
            return []
    vectors = sorted(result.data, key=lambda vector: vector.index)
    if len(vectors) != len(parts) or any(len(v.embedding) != 1536 for v in vectors):
        return []
    return [v.embedding for v in vectors]


async def index(owner: int, paid: Callable) -> None:
    async with engine.connect() as c:
        pending = await rows(
            c,
            """
            SELECT p.id,p.version,p.body FROM posts p
            JOIN users u ON u.id=p.owner AND u.channel=p.channel
            WHERE p.owner=:owner AND u.active AND u.started AND btrim(p.body)<>''
              AND NOT EXISTS (SELECT FROM vectors v WHERE v.post=p.id AND v.version=p.version)
            ORDER BY p.id
        """,
            owner=owner,
        )
    for post in pending:
        vectors = await embed(post.body, paid)
        if not vectors:
            return
        async with engine.begin() as c:
            # Правка или очистка за время ответа модели делает старые векторы бесполезными.
            if not await one(
                c,
                "SELECT id FROM posts WHERE id=:id AND version=:v FOR UPDATE",
                id=post.id,
                v=post.version,
            ):
                continue
            for part, embedding in enumerate(vectors):
                await run(
                    c,
                    """INSERT INTO vectors(post,version,part,embedding)
                    VALUES (:post,:v,:part,CAST(:embedding AS vector))
                    ON CONFLICT(post,part) DO UPDATE SET version=excluded.version,embedding=excluded.embedding""",
                    post=post.id,
                    v=post.version,
                    part=part,
                    embedding=json.dumps(embedding),
                )
