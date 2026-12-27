"""Поиск в архиве канала. Границы периода включают оба дня по времени приложения."""

from collections.abc import Callable
from datetime import date
from typing import Any
from zoneinfo import ZoneInfo

from .config import settings
from .db import engine, rows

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
