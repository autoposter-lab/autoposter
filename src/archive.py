import json
from datetime import UTC, datetime

from .agent import links
from .config import settings
from .db import engine, one, rows, run
from .queue import enqueue
from .usage import Meter


def export(data, user):
    if len(data) > settings.export_limit:
        raise ValueError("Файл слишком большой.")
    try:
        raw = json.loads(data)
        if not isinstance(raw, dict):
            raise TypeError
        if "chats" in raw or "personal_information" in raw:
            raise ValueError(
                "В этом файле история всего аккаунта. Выгрузите историю одного канала."
            )
        if raw.get("type") not in ("private_channel", "public_channel") or not isinstance(
            raw.get("messages"), list
        ):
            raise TypeError
        number = raw["id"]
        if (
            isinstance(number, str)
            and number.isascii()
            and number.isdecimal()
            and len(number) <= 12
        ):
            number = int(number)
        if type(number) is not int:
            raise TypeError
        if (
            not 0 < number < 10**12
            or not isinstance(raw.get("name"), str)
            or not raw["name"].strip()
        ):
            raise TypeError
    except (TypeError, KeyError, json.JSONDecodeError, UnicodeError, RecursionError):
        raise ValueError("Нужен result.json одного канала в формате JSON.") from None
    channel = -(10**12) - number
    if user["channel"] and user["channel"] != channel:
        raise ValueError(f"Уже привязан канал «{user['name']}». Сменить его можно через /reset.")
    return channel, raw


def inspect(data, user):
    return export(data, user)[1]["name"]


async def start_import(c, user, data):
    channel, raw = export(data, user)
    owner = user["id"]
    if (await status(c, owner))["importing"]:
        raise ValueError("Дождитесь окончания загрузки.")
    posts = [p for m in raw["messages"] if (p := parse(m))]
    skipped = len(raw["messages"]) - len(posts)
    if posts and user["channel"] is None:
        # Привязка действительна только вместе с первой сохранённой публикацией.
        await merge(c, owner, channel, posts[0])
        await run(
            c,
            "UPDATE users SET channel=:ch,name=:name WHERE id=:o AND channel IS NULL",
            ch=channel,
            name=raw["name"],
            o=owner,
        )
    job = await one(
        c,
        """INSERT INTO imports(owner,payload,skipped,state,saved)
        VALUES(:o,CAST(:posts AS jsonb),:n,:state,:saved) RETURNING id""",
        o=owner,
        posts=json.dumps(posts) if posts else None,
        n=skipped,
        state="queued" if posts else "done",
        saved=None if posts else 0,
    )
    if posts:
        await enqueue(c, "import", job["id"])


async def status(c, owner):
    result = await one(c, "SELECT count(*) AS count FROM posts WHERE owner=:o", o=owner)
    last = await one(
        c,
        """SELECT state IN ('queued','working','paid') AS importing,saved,skipped,error
        FROM imports WHERE owner=:o ORDER BY id DESC LIMIT 1""",
        o=owner,
    )
    return {
        "count": result["count"],
        "importing": False,
        "saved": None,
        "skipped": 0,
        "error": None,
        **(last or {}),
    }


async def clear(c, user):
    owner = user["id"]
    await run(c, "UPDATE users SET cleared=clock_timestamp() WHERE id=:o", o=owner)
    await run(c, "DELETE FROM imports WHERE owner=:o", o=owner)
    await run(c, "DELETE FROM posts WHERE owner=:o", o=owner)


def parse(m):
    if not isinstance(m, dict) or m.get("type", "message") not in ("message", "rich_message"):
        return None
    if any(
        m.get(k)
        for k in (
            "forwarded_from",
            "forward_from_chat",
            "forward_origin",
            "is_automatic_forward",
            "comment",
        )
    ):
        return None
    try:
        ident = int(m.get("message_id") or m["id"])
        date = int(m.get("date_unixtime") or m["date"])
        edited = int(m.get("edited_unixtime") or m.get("edit_date") or date)
        if ident <= 0 or ident >= 2**63 or not 0 < date <= edited < 253402300800:
            return None
    except (KeyError, ValueError, TypeError, OverflowError):
        return None
    urls = []
    media = any(
        m.get(k)
        for k in ("photo", "document", "file", "video", "audio", "voice", "sticker", "media_type")
    )

    def read(v):
        nonlocal media
        if isinstance(v, str):
            return v
        if isinstance(v, list):
            return "".join(map(read, v))
        if not isinstance(v, dict):
            return ""
        if v.get("type") in (
            "photo",
            "file",
            "document",
            "video",
            "audio",
            "animation",
            "voice_note",
        ):
            media = True
        for key in ("url", "href"):
            if isinstance(v.get(key), str):
                urls.append(v[key])
        if "text" in v:
            return read(v["text"])
        # Внутри строки фрагменты с разным оформлением примыкают друг к другу.
        # Абзацы, пункты списка и ячейки таблицы разделяем переводом строки.
        parts: list[str] = []
        for key in ("blocks", "items", "caption", "rows", "cells"):
            if key not in v:
                continue
            value = v[key]
            if key != "caption" and isinstance(value, list):
                parts.extend(map(read, value))
            else:
                parts.append(read(value))
        return "\n".join(parts)

    rich = m.get("rich_message")
    if isinstance(rich, dict) and isinstance(rich.get("blocks"), list):
        body = "\n".join(filter(None, map(read, rich["blocks"])))
    else:
        body = read(m.get("text") or m.get("caption"))
    read(m.get("entities") or m.get("caption_entities") or m.get("text_entities"))
    if "\x00" in body or (not body.strip() and not media):
        return None
    return {
        "mid": ident,
        "date": date,
        "edited": edited,
        "body": body,
        "media": media,
        "links": list(dict.fromkeys(urls + links(body))),
    }


async def merge(c, owner, channel, p, event=None):
    row = await one(
        c,
        """INSERT INTO posts(owner,channel,message_id,published,edited,event,body,media,links)
        VALUES(:o,:ch,:mid,to_timestamp(:date),to_timestamp(:edited),:event,:body,:media,CAST(:links AS jsonb))
        ON CONFLICT(owner,channel,message_id) DO UPDATE SET
          edited=excluded.edited,event=excluded.event,media=excluded.media,links=excluded.links,
          body=excluded.body,version=posts.version+(posts.body<>excluded.body)::int
        WHERE excluded.edited>posts.edited OR
            (excluded.edited=posts.edited AND excluded.event>posts.event)
        RETURNING id,version""",
        o=owner,
        ch=channel,
        event=event,
        **{**p, "links": json.dumps(p["links"])},
    )
    if row:
        await run(
            c, "DELETE FROM vectors WHERE post=:id AND version<>:v", id=row["id"], v=row["version"]
        )


async def process_import(item_id):
    async with engine.begin() as c:
        user = await one(
            c,
            """SELECT u.* FROM users u JOIN imports i ON u.id=i.owner
            WHERE i.id=:id AND active AND started FOR UPDATE OF u""",
            id=item_id,
        )
        if not user:
            return
        job = await one(c, "SELECT * FROM imports WHERE id=:id FOR UPDATE", id=item_id)
        if not job or job["state"] not in ("working", "paid", "queued"):
            return
        if job["state"] == "paid":
            await run(
                c,
                "UPDATE imports SET state='done',error='Поиск по смыслу неполный' WHERE id=:id",
                id=item_id,
            )
            return
        if job["payload"]:
            for post in job["payload"]:
                await merge(c, user["id"], user["channel"], post)
        attempt = job["attempt"] + 1
        await run(
            c,
            """UPDATE imports SET saved=coalesce(saved,jsonb_array_length(payload)),
            payload=NULL,state='working',attempt=:a WHERE id=:id""",
            id=item_id,
            a=attempt,
        )
    from .search import index

    error = None
    try:
        await index(user["id"], Meter(user["id"], "import", item_id, attempt))
    except ValueError:
        error = "Поиск по смыслу неполный."
    async with engine.begin() as c:
        await run(
            c,
            """UPDATE imports SET state='done',error=:error WHERE id=:id
            AND attempt=:a AND state IN ('paid','working')""",
            error=error,
            id=item_id,
            a=attempt,
        )


async def sent(c, owner, message, event=None):
    user = await one(
        c, "SELECT * FROM users WHERE id=:o AND active AND started FOR UPDATE", o=owner
    )
    if not user or not user["connected"] or user["channel"] != message.chat.id:
        return
    p = parse(message.model_dump(mode="json", exclude_none=True))
    if not p:
        return
    connected = user["connected"].replace(microsecond=0)
    cutoff = max(connected, user["cleared"] or connected)
    if datetime.fromtimestamp(p["date"], UTC) < cutoff and not await one(
        c,
        "SELECT id FROM posts WHERE owner=:o AND channel=:ch AND message_id=:mid",
        o=owner,
        ch=message.chat.id,
        mid=p["mid"],
    ):
        return
    await merge(c, owner, message.chat.id, p, event)


async def channel_post(bot, message, event):
    from .publishing import rights

    async with engine.connect() as c:
        authors = await rows(
            c,
            """SELECT id FROM users WHERE active AND started
            AND channel=:ch AND connected IS NOT NULL""",
            ch=message.chat.id,
        )
    for author in authors:
        try:
            await rights(bot, author["id"], message.chat.id)
        except ValueError:
            continue
        async with engine.begin() as c:
            await sent(c, author["id"], message, event)
