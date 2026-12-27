"""HTTP-интерфейс Mini App. Личность автора берём только из данных запуска Telegram."""

from dataclasses import dataclass
from time import time
from typing import Annotated, Any, Literal
from uuid import UUID

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.utils.web_app import safe_parse_webapp_init_data
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncConnection

from . import archive, cards, files, publishing, rich
from .config import settings
from .db import engine, one, rows
from .onboarding import DESCRIPTION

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
        # После сброса или повторной выдачи доступа старые локальные копии не предлагаем.
        response.headers["X-Editor-Account"] = f"{user['id']}:{user['valid_after']}"
        try:
            yield Session(c, user, request.app.state.bot)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except (TelegramAPIError, TimeoutError) as exc:
            raise HTTPException(502, "Не удалось получить ответ от Telegram.") from exc


# Завершаем транзакцию до успешного ответа клиенту.
Authorized = Annotated[Session, Depends(session, scope="function")]

POSTS = """SELECT d.*, r.due, r.id AS release_id, r.state AS release_state,
    CASE WHEN r.due IS NOT NULL THEN 'scheduled'
         WHEN d.published=d.version THEN 'published' ELSE 'draft' END AS status
    FROM dialogs d LEFT JOIN releases r ON r.dialog=d.id AND r.state IN ('pending','sending')
    WHERE d.owner=:o"""


async def dialog(s: Session, post_id: int, *, lock=False):
    sql = POSTS + " AND d.id=:id"
    if lock:
        sql += " FOR UPDATE OF d"
    d = await one(s.c, sql, o=s.owner, id=post_id)
    if not d or not d["document"]:
        raise HTTPException(404, "Пост недоступен.")
    return d


def summary(d):
    return {
        "id": d["id"],
        "title": " ".join(cards.plain(d["document"]).split())[:120],
        "topic": d["title"] or "Общий диалог",
        "dialog_url": cards.dialog_url(d),
        "status": d.get("status", "draft"),
        "scheduled_at": publishing.local(d["due"]).strftime(publishing.ISO_FORMAT)
        if d.get("due")
        else None,
        "timezone": settings.timezone,
        "locked": bool(d.get("release_id")),
        "release_id": d.get("release_id") if d.get("release_state") == "pending" else None,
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
async def posts(s: Authorized, status: Literal["draft", "scheduled", "published"] = "draft"):
    dialogs = await rows(
        s.c,
        f"SELECT * FROM ({POSTS}) AS posts WHERE document IS NOT NULL AND status=:status ORDER BY due, id DESC",
        status=status,
        o=s.owner,
    )
    return [summary(d) for d in dialogs]


@router.get("/posts/{post_id}")
async def post(s: Authorized, post_id: int):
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
async def create(s: Authorized, data: NewPost):
    # Первый запрос мог завершиться на сервере до потери ответа в редакторе.
    d = await one(
        s.c,
        POSTS + " AND d.request_id=:request",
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
async def edit(s: Authorized, post_id: int, data: EditPost):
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
async def channel(s: Authorized):
    connected = s.user["connected"] is not None
    if connected:
        try:
            await publishing.rights(s.bot, s.owner, s.user["channel"])
        except ValueError:
            connected = False
    return {
        "name": s.user["name"],
        "connected": connected,
        "can_publish": connected,
        **await archive.status(s.c, s.owner),
    }


@router.post("/releases/{release_id}/cancel")
async def cancel(s: Authorized, release_id: int):
    await publishing.cancel(s.c, s.bot, s.owner, release_id)
    return {}


@router.post("/posts/{post_id}/preview")
async def preview(s: Authorized, post_id: int, version: int | None = None):
    d = await dialog(s, post_id, lock=True)
    if version is None:
        current = d["status"] == "published"
    else:
        current = d["version"] == version and not d["release_id"]
    if not current:
        raise HTTPException(409, "Пост изменился. Откройте его заново.")
    await publishing.preview(s.c, s.bot, d)
    return {"dialog_url": cards.dialog_url(d)}


class Choice(BaseModel):
    time: str


@router.get("/calendar/{token}")
async def calendar(s: Authorized, token: str):
    return await publishing.calendar(s.c, s.owner, token)


@router.post("/calendar/{token}")
async def choose_time(s: Authorized, token: str, choice: Choice):
    return await publishing.choose_time(s.c, s.bot, s.owner, token, choice.time)


async def export_file(request: Request) -> bytes:
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > settings.export_limit:
            raise HTTPException(413, "Файл слишком большой.")
        data.extend(chunk)
    return bytes(data)


@router.post("/archive/inspect")
async def inspect_archive(s: Authorized, request: Request):
    return {"name": archive.inspect(await export_file(request), s.user)}


@router.post("/archive")
async def import_archive(s: Authorized, request: Request):
    await archive.start_import(s.c, s.user, await export_file(request))
    return {}


@router.delete("/archive")
async def clear_archive(s: Authorized):
    await archive.clear(s.c, s.user)
    return {}


@router.get("/files/{file_id}")
async def material(s: Authorized, file_id: int):
    data, mime = await files.download(s.c, s.owner, file_id)
    return Response(
        data,
        media_type=mime,
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )
