"""HTTP-интерфейс Mini App. Личность автора берём только из данных запуска Telegram."""

from dataclasses import dataclass
from time import time
from typing import Annotated, Any
from uuid import UUID

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.utils.web_app import safe_parse_webapp_init_data
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncConnection

from . import cards, files, publishing, rich
from .config import settings
from .db import engine, one, rows
from .onboarding import DESCRIPTION
from .usage import LIMIT, limited

router = APIRouter(prefix="/api")


@dataclass
class Session:
    c: AsyncConnection
    user: Any
    bot: Bot

    @property
    def owner(self) -> int:
        return self.user["id"]


async def session(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    denied = HTTPException(401, "Откройте приложение заново через Telegram.")
    scheme, _, data = request.headers.get("Authorization", "").partition(" ")
    if scheme != "tma" or not settings.token:
        raise denied
    try:
        launch = safe_parse_webapp_init_data(settings.token, data)
    except ValueError:
        raise denied from None
    issued = launch.auth_date.timestamp()
    if not launch.user or not 0 <= time() - issued <= settings.auth_age:
        raise denied

    async with engine.begin() as c:
        sql = "SELECT * FROM users WHERE id=:id AND active"
        if request.method != "GET":
            # Сброс, отзыв доступа и первое сохранение тоже блокируют строку автора.
            sql += " FOR UPDATE"
        user = await one(c, sql, id=launch.user.id)
        if not user:
            raise HTTPException(403, "Нет доступа")
        if issued < user["valid_after"]:
            raise denied
        if not user["started"]:
            raise HTTPException(403, DESCRIPTION + "\nВведите /start.")
        try:
            yield Session(c, user, request.app.state.bot)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except (TelegramAPIError, TimeoutError) as exc:
            raise HTTPException(502, "Не удалось получить ответ от Telegram.") from exc


# Завершаем транзакцию до успешного ответа клиенту.
Authorized = Annotated[Session, Depends(session, scope="function")]


async def working(s: Authorized):
    if await limited(s.c, s.owner):
        raise HTTPException(429, LIMIT)
    return s


Author = Annotated[Session, Depends(working)]


async def dialog(s: Session, post_id: int, *, lock=False):
    sql = "SELECT * FROM dialogs WHERE owner=:o AND id=:id AND document IS NOT NULL"
    if lock:
        sql += " FOR UPDATE"
    d = await one(s.c, sql, o=s.owner, id=post_id)
    if not d:
        raise HTTPException(404, "Пост недоступен.")
    return d


def summary(d):
    return {
        "id": d["id"],
        "title": " ".join(cards.plain(d["document"]).split())[:120],
        "topic": d["title"] or "Общий диалог",
        "dialog_url": cards.dialog_url(d),
        "status": "draft",
    }


async def details(s: Session, d):
    return {
        **summary(d),
        "document": d["document"],
        "version": d["version"],
        "attachment_id": d["attachment_id"],
        "files": await files.available(s.c, d["id"]),
    }


@router.get("/posts")
async def posts(s: Author):
    dialogs = await rows(
        s.c,
        "SELECT * FROM dialogs WHERE owner=:o AND document IS NOT NULL ORDER BY id DESC",
        o=s.owner,
    )
    return [summary(d) for d in dialogs]


@router.get("/posts/{post_id}")
async def post(s: Author, post_id: int):
    return await details(s, await dialog(s, post_id))


class NewPost(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID
    document: dict


class EditPost(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int
    document: dict
    attachment_id: int | None


@router.post("/posts")
async def create(s: Author, data: NewPost):
    # Первый запрос мог завершиться на сервере до потери ответа в редакторе.
    d = await one(
        s.c,
        "SELECT * FROM dialogs WHERE owner=:o AND request_id=:request",
        o=s.owner,
        request=data.request_id,
    )
    if d:
        if not d["document"]:
            raise HTTPException(404, "Пост удалён.")
        return await details(s, d)

    rich.validate(data.document)
    title = " ".join(cards.plain(data.document).split())[:64]
    if not title:
        raise ValueError("Введите текст поста.")
    if any(node["type"] == "attachmentImage" for node in data.document["content"]):
        raise ValueError("Сначала сохраните черновик без вложений.")

    try:
        topic = await s.bot.create_forum_topic(s.owner, title)
    except (TelegramAPIError, TimeoutError) as exc:
        raise HTTPException(
            502, "Не удалось создать тему для поста. Текст остался в редакторе"
        ) from exc
    d = await one(
        s.c,
        """INSERT INTO dialogs(owner,thread,title,request_id)
        VALUES(:o,:thread,:title,:request) RETURNING *""",
        o=s.owner,
        thread=topic.message_thread_id,
        title=title,
        request=data.request_id,
    )
    saved = await cards.save(s.c, d, 0, data.document)
    await cards.card(s.c, s.bot, saved)
    return await details(s, saved)


@router.put("/posts/{post_id}")
async def edit(s: Author, post_id: int, data: EditPost):
    d = await dialog(s, post_id, lock=True)
    rich.validate(data.document)
    await files.validate_files(s.c, post_id, data.document, data.attachment_id)
    try:
        saved = await cards.save(
            s.c, d, data.version, data.document, data.attachment_id, manual=d["manual"]
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    await cards.card(s.c, s.bot, saved)
    return await details(s, saved)


@router.get("/channel")
async def channel(s: Author):
    connected = s.user["connected"] is not None
    if connected:
        try:
            await publishing.rights(s.bot, s.owner, s.user["channel"])
        except ValueError:
            connected = False
    return {"name": s.user["name"], "connected": connected, "can_publish": connected}
