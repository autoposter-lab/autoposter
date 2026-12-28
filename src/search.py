"""Поиск в архиве канала. Границы периода включают оба дня по времени приложения."""

import asyncio
import json
from collections.abc import Callable
from datetime import date
from itertools import takewhile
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


class InvalidQuery(ValueError):
    """Агент может исправить параметры запроса и повторить поиск."""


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
    except (TypeError, ValueError):
        raise InvalidQuery("Для поиска укажите даты в формате ГГГГ-ММ-ДД.") from None

    if params["start"] and params["end"] and params["start"] > params["end"]:
        raise InvalidQuery("Дата начала поиска позже даты окончания.")

    if action == "recent":
        sql = f"SELECT {FIELDS}, left(p.body,500) AS body {SCOPE} ORDER BY p.published DESC,p.message_id DESC LIMIT 10"
    elif action == "read":
        if type(message_id) is not int or not 0 < message_id < 2**63:
            raise InvalidQuery("Укажите положительный номер сообщения из архива.")
        sql = f"SELECT {FIELDS}, p.body {SCOPE} AND p.message_id=:message_id"
        params["message_id"] = message_id
    elif action == "search" and isinstance(query, str) and query.strip() and "\x00" not in query:
        return await hybrid(query, params, paid)
    else:
        raise InvalidQuery("Уточните запрос для поиска по архиву.")

    async with engine.connect() as c:
        matches = await rows(c, sql, **params)
    return {"posts": [format_post(row) for row in matches]}


async def hybrid(query: str, params: dict, paid: Callable) -> dict:
    # При поиске обновляем одну страницу выдачи. Полный архив индексируется при импорте.
    if settings.api_key:
        await index_pending(params, paid, limit=10)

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
    vectors = await embed(query, paid) if coverage.indexed else []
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
# Даже при максимальной длине каждого фрагмента в запросе не больше 131056 токенов.
BATCH_SIZE = 16


def split_input(text: str) -> list[str] | list[list[int]]:
    # Токен содержит минимум один байт. Короткие посты отправляем целиком без словаря.
    if len(text.encode()) <= MAX_TOKENS:
        return [text]
    tokens = tiktoken.get_encoding("cl100k_base").encode_ordinary(text)
    return [tokens[i : i + MAX_TOKENS] for i in range(0, len(tokens), MAX_TOKENS)]


async def embed(
    text: str | list[str], paid: Callable, *, current: Callable | None = None
) -> list[list[float]]:
    if not settings.api_key:
        return []
    parts = await asyncio.to_thread(split_input, text) if isinstance(text, str) else text
    embeddings: list[list[float]] = []
    async with AsyncOpenAI(
        api_key=settings.api_key,
        base_url="https://api.openai.com/v1",
        max_retries=0,
        timeout=float(settings.timeout),
    ) as client:
        for offset in range(0, len(parts), BATCH_SIZE):
            batch = parts[offset : offset + BATCH_SIZE]
            try:
                async with paid(MODEL, "embedding") as usage:
                    # Пока проверяли лимит, автор мог очистить архив.
                    if current and not await current():
                        usage.update(input_tokens=0, output_tokens=0, cost=0)
                        return []
                    result = await client.embeddings.create(input=batch, model=MODEL)
                    if result.usage:
                        usage.update(input_tokens=result.usage.prompt_tokens, output_tokens=0)
            except OpenAIError:
                return []
            vectors = sorted(result.data, key=lambda vector: vector.index)
            if len(vectors) != len(batch) or any(
                i != v.index or len(v.embedding) != 1536 for i, v in enumerate(vectors)
            ):
                return []
            embeddings.extend(v.embedding for v in vectors)
    return embeddings


async def index(owner: int, paid: Callable) -> None:
    params = {"owner": owner, "start": None, "end": None, "tz": settings.timezone}
    if not await index_pending(params, paid, limit=None):
        raise ValueError("Поиск по смыслу неполный.")


async def index_pending(params: dict, paid: Callable, limit: int | None) -> bool:
    before, last_id = None, None
    while limit is None or limit > 0:
        async with engine.begin() as c:
            # Блокируем только индексацию автора. Правки и очистка доступны во время вызова API.
            if limit is None:
                await run(c, "SELECT pg_advisory_xact_lock(:owner)", owner=params["owner"])
            else:
                lock = await one(
                    c, "SELECT pg_try_advisory_xact_lock(:owner) AS acquired", owner=params["owner"]
                )
                if not lock.acquired or await one(
                    c,
                    "SELECT 1 FROM imports WHERE owner=:owner AND state IN ('queued','working','paid') LIMIT 1",
                    owner=params["owner"],
                ):
                    return False

            pending = await rows(
                c,
                f"""
                SELECT p.id,p.version,p.published,p.body {SCOPE} AND btrim(p.body)<>''
                  AND (CAST(:before AS timestamptz) IS NULL OR (p.published,p.id)<(:before,:last_id))
                  AND NOT EXISTS (SELECT FROM vectors v WHERE v.post=p.id AND v.version=p.version)
                ORDER BY p.published DESC,p.id DESC LIMIT :size
            """,
                **params,
                before=before,
                last_id=last_id,
                size=min(limit, BATCH_SIZE) if limit is not None else BATCH_SIZE,
            )
            if not pending:
                return True

            # API принимает либо строки, либо массивы токенов. Длинный пост обрабатываем отдельно.
            posts = list(takewhile(lambda p: len(p.body.encode()) <= MAX_TOKENS, pending)) or [
                pending[0]
            ]
            groups = await embed_posts(c, posts, paid)
            if not groups:
                return False

            await save_vectors(c, params["owner"], posts, groups)

            before, last_id = posts[-1].published, posts[-1].id
            if limit is not None:
                limit -= len(posts)
    return True


async def embed_posts(c, posts, paid: Callable) -> list[list[list[float]]]:
    versions = {post.id: post.version for post in posts}

    async def current() -> bool:
        saved = await rows(c, "SELECT id,version FROM posts WHERE id=ANY(:ids)", ids=list(versions))
        return {p.id: p.version for p in saved} == versions

    if len(posts) == 1:
        vectors = await embed(posts[0].body, paid, current=current)
        return [vectors] if vectors else []
    vectors = await embed([post.body for post in posts], paid, current=current)
    return [[vector] for vector in vectors]


async def save_vectors(c, owner: int, posts, groups: list[list[list[float]]]) -> None:
    if not await one(
        c,
        "SELECT id FROM users WHERE id=:owner AND active AND started FOR UPDATE",
        owner=owner,
    ):
        raise ValueError("Нет доступа")
    for post, group in zip(posts, groups, strict=True):
        # Сохраняем все фрагменты одной версии вместе, пока текст ещё актуален.
        if not await one(
            c,
            "SELECT id FROM posts WHERE id=:id AND version=:v FOR UPDATE",
            id=post.id,
            v=post.version,
        ):
            continue
        for part, embedding in enumerate(group):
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
