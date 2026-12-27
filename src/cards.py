import json
from aiogram.types import InlineKeyboardButton as Button, InlineKeyboardMarkup
from aiogram.exceptions import TelegramAPIError
from .onboarding import web
from .db import one, run
from .dialogs import dialog_url as dialog_url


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


async def card(c, bot, d):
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
    markup = InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None
    if d["card"]:
        try:
            await bot.edit_message_text(
                text, chat_id=d["owner"], message_id=d["card"], reply_markup=markup
            )
            return
        except TelegramAPIError as exc:
            if "not found" not in exc.message.lower():
                return
        except TimeoutError:
            return
    try:
        sent = await bot.send_message(
            d["owner"], text, message_thread_id=d["thread"] or None, reply_markup=markup
        )
        await run(c, "UPDATE dialogs SET card=:card WHERE id=:id", card=sent.message_id, id=d["id"])
    except (TelegramAPIError, TimeoutError):
        pass
