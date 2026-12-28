from contextlib import suppress

from aiogram.exceptions import TelegramAPIError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .access import admin, participant, reset
from .cards import card, edit_action, save
from .db import engine, one, run
from .dialogs import dialog, name_topic, new_topic
from .onboarding import greet
from .queue import enqueue
from .telegram_text import chat_links, manual_document
from .usage import LIMIT, limited


async def receive(bot, update):
    post = update.channel_post or update.edited_channel_post
    if post:
        from .archive import channel_post

        await channel_post(bot, post, update.update_id)
        return
    callback = update.callback_query
    message = callback.message if callback else update.message
    sender = callback.from_user if callback else getattr(message, "from_user", None)
    if (
        not message
        or not sender
        or message.chat.type != "private"
        or message.chat.id != sender.id
        or not hasattr(message, "message_thread_id")
    ):
        return
    owner = sender.id
    text = message.text or ""
    action = text.split(maxsplit=1)[0] if text.startswith("/") else ""
    if callback:
        action = callback.data or ""
        with suppress(TelegramAPIError):
            await bot.answer_callback_query(callback.id)
    elif action not in (
        "/start",
        "/help",
        "/new",
        "/cancel",
        "/post",
        "/reset",
        "/users",
        "/grant_access",
        "/revoke_access",
    ):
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
        if action == "/reset" or action.startswith(("reset:", "keep:")):
            await reset(c, bot, user, action)
            return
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


async def save_manual(c, bot, d, text, entities, skip=0):
    document = manual_document(text, entities, skip)
    fresh = await save(c, d, d["version"], document, manual=True)
    await name_topic(c, bot, d, text[skip:])
    await card(c, bot, fresh)


async def route(c, bot, d, message, action):
    owner, thread = d["owner"], d["thread"] or None
    text = message.text or message.caption or ""
    entities = (message.entities if message.text else message.caption_entities) or []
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
        skip = len(action) + 1
        if action == "/post" and text[skip:].strip():
            await save_manual(c, bot, d, text, entities, skip)
            return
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
    if action.startswith(("delete:", "erase:", "keepdraft:", "ai:")):
        await edit_action(c, bot, d, action)
        return
    if action or message.chat_shared or d["waiting"] == "date":
        from .publishing import handle

        if await handle(c, bot, d, message, action):
            return
    if action:
        return
    if message.document or message.photo:
        from .files import store_file

        await store_file(c, bot, d, message)
    if d["waiting"] == "post" and text:
        await save_manual(c, bot, d, text, entities)
        return
    if d["manual"] and text:
        raise ValueError(
            "Я сохранил только первое сообщение. Чтобы добавить продолжение, нажмите „Редактировать“. Если нужна моя помощь, нажмите „Доработать с ИИ“"
        )
    urls, only_links = chat_links(text, entities)
    for url in urls:
        await run(
            c, "INSERT INTO materials(dialog,name,mime) VALUES(:d,:url,'url')", d=d["id"], url=url
        )
    if not text.strip() or only_links:
        if message.document or message.photo or urls:
            await receipt(c, bot, d)
        return
    if await limited(c, owner):
        raise ValueError(LIMIT)
    await name_topic(c, bot, d, text)
    await run(c, "UPDATE dialogs SET receipt=NULL WHERE id=:id", id=d["id"])
    job = await one(
        c,
        """INSERT INTO jobs(dialog,prompt,cutoff)
        SELECT :d,:text,coalesce(max(id),0) FROM materials WHERE dialog=:d RETURNING id""",
        d=d["id"],
        text=text,
    )
    await enqueue(c, "generate", job["id"], dialog=d["id"])


async def receipt(c, bot, d):
    count = await one(c, "SELECT count(*) n FROM materials WHERE dialog=:id", id=d["id"])
    text = f"Материалы получены ({count['n']}). Что с ними сделать?"
    if d["receipt"]:
        with suppress(TelegramAPIError, TimeoutError):
            await bot.edit_message_text(text, chat_id=d["owner"], message_id=d["receipt"])
            return
    sent = await bot.send_message(d["owner"], text, message_thread_id=d["thread"] or None)
    await run(c, "UPDATE dialogs SET receipt=:m WHERE id=:id", m=sent.message_id, id=d["id"])
