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
        return await hybrid(query, params, paid)
    else:
        raise ValueError("Уточните запрос для поиска по архиву.")

    async with engine.connect() as c:
        matches = await rows(c, sql, **params)
    return {"posts": [format_post(row) for row in matches]}


async def hybrid(query: str, params: dict, paid: Callable) -> dict:
    # Оставляем по вызову на вектор запроса и финальный ответ автору.
    remaining = getattr(paid, "remaining", lambda: settings.max_calls)
    budget = remaining() if settings.api_key else 0
    ready = budget >= 2
    if budget > 2:
        ready = await index_pending(params, paid, limit=budget - 2)

    async with engine.connect() as c:
        coverage = await one(
            c,
            f"""
            SELECT count(*) AS total, count(*) FILTER(WHERE EXISTS (
                SELECT FROM vectors v WHERE v.post=p.id AND v.version=p.version
            )) AS indexed {SCOPE} AND btrim(p.body)<>''
        """,
            **params,
        )
    vectors = await embed(query, paid) if coverage.indexed and ready else []
    # Обе выдачи строятся на одном снимке архива. Вклад публикации в каждом списке
    # зависит от места, а для нескольких фрагментов учитываем ближайший.
    sql = f"""
        WITH eligible AS (
            SELECT p.* {SCOPE} AND btrim(p.body)<>''
        ), words AS (
            SELECT id, row_number() OVER (ORDER BY ts_rank(to_tsvector('russian',body),
                plainto_tsquery('russian',:query)) DESC, published DESC, id DESC) AS position
            FROM eligible
            WHERE to_tsvector('russian',body) @@ plainto_tsquery('russian',:query)
        ), semantic AS (
            SELECT p.id, row_number() OVER (
                ORDER BY min(v.embedding <=> CAST(:vector AS vector)),p.id DESC
            ) AS position
            FROM eligible p JOIN vectors v ON v.post=p.id AND p.version=v.version
            WHERE CAST(:vector AS vector) IS NOT NULL GROUP BY p.id
        )
        SELECT {FIELDS}, ts_headline('russian',p.body,plainto_tsquery('russian',:query)) AS body
        FROM eligible p LEFT JOIN words w USING(id) LEFT JOIN semantic s USING(id)
        WHERE w.position IS NOT NULL OR s.position IS NOT NULL
        ORDER BY coalesce(1.0/(60+w.position),0)+coalesce(1.0/(60+s.position),0) DESC,
                 p.published DESC,p.message_id DESC LIMIT 10
    """
    async with engine.connect() as c:
        matches = await rows(
            c, sql, **params, query=query, vector=json.dumps(vectors[0]) if vectors else None
        )
    return {
        "posts": [format_post(row) for row in matches],
        "incomplete": coverage.total > coverage.indexed or bool(coverage.total and not vectors),
    }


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
    params = {"owner": owner, "start": None, "end": None, "tz": settings.timezone}
    if not await index_pending(params, paid, limit=None):
        raise ValueError("Поиск по смыслу неполный.")


async def index_pending(params: dict, paid: Callable, limit: int | None) -> bool:
    async with engine.connect() as c:
        pending = await rows(
            c,
            f"""
            SELECT p.id,p.version,p.body {SCOPE} AND btrim(p.body)<>''
              AND NOT EXISTS (SELECT FROM vectors v WHERE v.post=p.id AND v.version=p.version)
            ORDER BY p.published DESC,p.id DESC LIMIT :limit
        """,
            **params,
            limit=limit,
        )

    for post in pending:
        vectors = await embed(post.body, paid)
        if not vectors:
            return False
        async with engine.begin() as c:
            # Правка или очистка за время ответа модели делает старые векторы бесполезными.
            if not await one(
                c,
                """SELECT p.id FROM posts p JOIN users u ON u.id=p.owner
                   WHERE p.id=:id AND p.version=:v AND u.active AND u.started FOR UPDATE OF p""",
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
    return True
