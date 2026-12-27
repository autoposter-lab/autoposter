"""HTTP-интерфейс Mini App. Личность автора берём только из данных запуска Telegram."""

from dataclasses import dataclass
from time import time
from typing import Annotated, Any

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.utils.web_app import safe_parse_webapp_init_data
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncConnection

from . import cards, files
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
