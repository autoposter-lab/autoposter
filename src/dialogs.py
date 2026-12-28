from aiogram.exceptions import TelegramAPIError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .config import settings
from .db import one, run


def dialog_url(d):
    url = f"https://t.me/{settings.username}"
    return f"{url}/{d['thread']}" if d["thread"] else url


async def dialog(c, owner, thread):
    return await one(
        c,
        """INSERT INTO dialogs(owner,thread) VALUES (:o,:t)
        ON CONFLICT(owner,thread) DO UPDATE SET thread=excluded.thread RETURNING *""",
        o=owner,
        t=thread,
    )


async def new_topic(c, bot, owner, thread):
    try:
        topic = await bot.create_forum_topic(owner, "Новый пост")
    except (TelegramAPIError, TimeoutError):
        await bot.send_message(
            owner,
            "Не удалось создать тему. Попробуйте /new ещё раз.",
            message_thread_id=thread or None,
        )
        return
    d = await dialog(c, owner, topic.message_thread_id)
    await bot.send_message(owner, dialog_url(d), message_thread_id=thread or None)
    button = InlineKeyboardButton(text="Создать пост", callback_data="post")
    await bot.send_message(
        owner,
        "О чём будет этот пост?",
        message_thread_id=d["thread"],
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[button]]),
    )


async def name_topic(c, bot, d, text):
    if d["title"] or not text.strip():
        return
    title = " ".join(text.split())[:64]
    await run(c, "UPDATE dialogs SET title=:title WHERE id=:id", title=title, id=d["id"])
    if d["thread"]:
        try:
            await bot.edit_forum_topic(d["owner"], d["thread"], name=title)
        except (TelegramAPIError, TimeoutError):
            pass
