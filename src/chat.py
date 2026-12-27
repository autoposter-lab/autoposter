from contextlib import suppress

from aiogram.exceptions import TelegramAPIError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .access import admin, participant
from .cards import card, edit_action, paragraph, save
from .db import engine, one, run
from .dialogs import dialog, name_topic, new_topic
from .onboarding import greet
from .queue import enqueue


async def receive(bot, update):
    post = update.channel_post or update.edited_channel_post
    if post:
        from .archive import channel_post

        await channel_post(bot, post, update.update_id)
        return
    callback = update.callback_query
    message = callback.message if callback else update.message
    sender = callback.from_user if callback else getattr(message, "from_user", None)
    if not message or not sender or message.chat.type != "private" or message.chat.id != sender.id:
        return
    owner = sender.id
    action = (callback.data or "") if callback else (message.text or "").split(" ")[0]
    if callback:
        with suppress(TelegramAPIError):
            await bot.answer_callback_query(callback.id)
    elif not action.startswith("/"):
        action = ""
    async with engine.begin() as c:
        if not await one(
            c,
            "INSERT INTO updates VALUES (:id) ON CONFLICT DO NOTHING RETURNING id",
            id=update.update_id,
        ):
            return
        user = await participant(c, owner)
        if not user:
            await bot.send_message(owner, "Нет доступа")
            return
        thread = message.message_thread_id or 0
        if action.startswith("/") and action != "/cancel":
            await run(
                c,
                """UPDATE dialogs SET waiting=NULL,preview=NULL,chosen=NULL
                WHERE owner=:o AND thread=:t AND waiting IS NOT NULL""",
                o=owner,
                t=thread,
            )
        if (
            message.users_shared
            or action.startswith("access:")
            or action in ("/grant_access", "/revoke_access", "/users")
        ):
            await admin(c, bot, user, message, action)
            return
        if await greet(c, bot, user, thread, action):
            return
        if action == "/new":
            await new_topic(c, bot, owner, thread)
            return
        d = await dialog(c, owner, thread)
        try:
            await route(c, bot, d, message, action)
        except ValueError as exc:
            await bot.send_message(owner, str(exc), message_thread_id=thread or None)


async def route(c, bot, d, message, action):
    owner, thread = d["owner"], d["thread"] or None
    if action in ("post", "/post"):
        if d["document"]:
            raise ValueError(
                "Здесь уже есть пост. Для следующего откройте новую тему через /new и нажмите „Создать пост“"
            )
        if await one(
            c,
            "SELECT id FROM jobs WHERE dialog=:d AND state IN ('queued','working','paid') LIMIT 1",
            d=d["id"],
        ):
            raise ValueError("Дождитесь ответа или откройте другую тему через /new.")
        await run(c, "UPDATE dialogs SET waiting='post' WHERE id=:id", id=d["id"])
        cancel = InlineKeyboardButton(text="Отмена", callback_data="/cancel")
        await bot.send_message(
            owner,
            "Пришлите текст одним сообщением. Сохраню его как есть. Для длинного текста откройте „Мои посты“ и нажмите „Создать пост“. Отмена через /cancel.",
            message_thread_id=thread,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[cancel]]),
        )
        return
    if action == "/cancel" and d["waiting"] != "date":
        if not d["waiting"]:
            raise ValueError(
                "Сейчас отменять нечего. Запланированный пост можно отменить в „Моих постах“"
            )
        await run(c, "UPDATE dialogs SET waiting=NULL WHERE id=:id", id=d["id"])
        await bot.send_message(owner, "Ввод отменён.", message_thread_id=thread)
        return
    if action == "keep":
        return
    if action.startswith(("delete:", "erase:", "ai:")):
        await edit_action(c, bot, d, action)
        return
    if action or message.chat_shared or d["waiting"] == "date":
        from .publishing import handle

        if await handle(c, bot, d, message, action):
            return
    if action:
        return
    text = message.text or message.caption or ""
    if d["waiting"] == "post" and message.text:
        fresh = await save(c, d, d["version"], paragraph(text), manual=True)
        await name_topic(c, bot, d, text)
        await card(c, bot, fresh)
        return
    if d["manual"] and text:
        raise ValueError(
            "Я сохранил только первое сообщение. Чтобы добавить продолжение, нажмите „Редактировать“. Если нужна моя помощь, нажмите „Доработать с ИИ“"
        )
    if not text.strip():
        return
    await name_topic(c, bot, d, text)
    job = await one(
        c,
        """INSERT INTO jobs(dialog,prompt,cutoff)
        SELECT :d,:text,coalesce(max(id),0) FROM materials WHERE dialog=:d RETURNING id""",
        d=d["id"],
        text=text,
    )
    await enqueue(c, "generate", job["id"], dialog=d["id"])
    await bot.send_message(owner, "Задание принято.", message_thread_id=thread)
