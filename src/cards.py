import json
import secrets
from contextlib import suppress
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramAPIError
from aiogram.types import InlineKeyboardButton as Button
from aiogram.types import InlineKeyboardMarkup

from .config import settings
from .db import one, run
from .dialogs import dialog_url
from .onboarding import web

__all__ = ["card", "clear_actions", "dialog_url", "edit_action", "paragraph", "plain", "save"]


def plain(document: dict) -> str:
    if document.get("type") == "hardBreak":
        return "\n"
    if document.get("type") == "text":
        return document["text"]
    sep = "" if document.get("type") in ("paragraph", "heading", "codeBlock") else "\n"
    return sep.join(map(plain, document.get("content", [])))


def paragraph(text):
    return {
        "type": "doc",
        "content": [{"type": "paragraph", "content": [{"type": "text", "text": text}]}],
    }


async def clear_actions(bot, owner, message_id):
    with suppress(TelegramAPIError, TimeoutError):
        await bot.edit_message_reply_markup(chat_id=owner, message_id=message_id)


async def card(c, bot, d, *, preview_id=None):
    buttons = []
    key = f"{d['id']}:{d['version']}"
    if not d["document"]:
        text = "Черновик удалён"
    else:
        text = plain(d["document"])
        if len(text) > 4000:
            text = text[:3900] + "…\nОткройте весь пост в редакторе."
        buttons = [
            [
                web("Редактировать", f"?post={d['id']}"),
                Button(text="Опубликовать", callback_data=f"publish:{key}"),
            ],
            [Button(text="Удалить", callback_data=f"delete:{key}")],
        ]
        if d["manual"]:
            buttons.append([Button(text="Доработать с ИИ", callback_data=f"ai:{key}")])
    release = await one(
        c,
        """SELECT * FROM releases WHERE dialog=:id AND version=:v
        AND state IN ('pending','sending','sent') ORDER BY id DESC LIMIT 1""",
        id=d["id"],
        v=d["version"],
    )
    if release:
        buttons = []
        if release["state"] == "sent":
            number = str(release["channel"])[4:]
            text = f"Опубликовано: https://t.me/c/{number}/{release['message_id']}"
        elif release["state"] == "pending" and release["due"]:
            date = release["due"].astimezone(ZoneInfo(settings.timezone))
            text = f"Запланировано на {date:%d.%m.%Y %H:%M} {settings.timezone}\n{text[:3900]}"
            buttons = [[Button(text="Отменить публикацию", callback_data=f"stop:{release['id']}")]]
        else:
            text = "Пост отправляется."
    markup = InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None
    # При возврате заменяем сам предпросмотр, иначе кнопки поста останутся выше в чате.
    target = preview_id or d["card"]
    if target:
        try:
            await bot.edit_message_text(
                text, chat_id=d["owner"], message_id=target, reply_markup=markup
            )
        except (TelegramAPIError, TimeoutError) as exc:
            if not preview_id and "not found" not in str(exc).lower():
                return
            target = None
    if not target:
        try:
            sent = await bot.send_message(
                d["owner"], text, message_thread_id=d["thread"] or None, reply_markup=markup
            )
            target = sent.message_id
        except (TelegramAPIError, TimeoutError):
            return
    if target != d["card"]:
        await run(c, "UPDATE dialogs SET card=:card WHERE id=:id", card=target, id=d["id"])
    if preview_id:
        for previous in (d["card"], preview_id):
            if previous and previous != target:
                await clear_actions(bot, d["owner"], previous)


async def save(c, d, version, document, attachment_id=None, manual=False):
    if document is not None and not plain(document).strip():
        raise ValueError("Введите текст поста.")
    current = await one(
        c,
        """UPDATE dialogs SET document=CAST(:doc AS jsonb),version=version+1,
        attachment_id=:file,manual=:manual,waiting=NULL,preview=NULL,chosen=NULL,
        return_version=NULL,channel_request=NULL,delete_token=NULL
        WHERE id=:id AND owner=:owner AND version=:v AND NOT EXISTS
        (SELECT FROM releases WHERE dialog=:id AND state IN ('pending','sending'))
        RETURNING *""",
        doc=json.dumps(document) if document else None,
        file=attachment_id,
        manual=manual,
        id=d["id"],
        owner=d["owner"],
        v=version,
    )
    if not current:
        if await one(
            c,
            "SELECT id FROM releases WHERE dialog=:id AND state IN ('pending','sending')",
            id=d["id"],
        ):
            raise ValueError("Сначала отмените публикацию или дождитесь результата отправки.")
        raise ValueError("Вы уже изменили пост. Повторите просьбу, и я учту ваши правки")
    return current


async def edit_action(c, bot, d, action):
    key = f"{d['id']}:{d['version']}"
    if action == f"delete:{key}" and d["document"]:
        token = secrets.token_urlsafe(12)
        await run(c, "UPDATE dialogs SET delete_token=:token WHERE id=:id", token=token, id=d["id"])
        buttons = [
            [
                Button(text="Удалить", callback_data=f"erase:{token}"),
                Button(text="Отмена", callback_data=f"keepdraft:{token}"),
            ]
        ]
        await bot.send_message(
            d["owner"],
            "Удалить черновик? Переписка и файлы останутся в чате.",
            message_thread_id=d["thread"] or None,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        )
    elif d["delete_token"] and action == f"keepdraft:{d['delete_token']}":
        await run(c, "UPDATE dialogs SET delete_token=NULL WHERE id=:id", id=d["id"])
        await bot.send_message(
            d["owner"], "Черновик сохранён.", message_thread_id=d["thread"] or None
        )
    elif d["delete_token"] and action == f"erase:{d['delete_token']}" and d["document"]:
        await card(c, bot, await save(c, d, d["version"], None))
    elif action == f"ai:{key}" and d["manual"]:
        await run(
            c,
            "UPDATE dialogs SET manual=false,waiting=NULL,preview=NULL,chosen=NULL WHERE id=:id",
            id=d["id"],
        )
        await card(c, bot, {**d, "manual": False})
        await bot.send_message(
            d["owner"], "Что изменить в посте?", message_thread_id=d["thread"] or None
        )
    else:
        raise ValueError("Откройте актуальную карточку поста.")
