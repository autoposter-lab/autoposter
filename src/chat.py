from .cards import edit_action
from .dialogs import dialog, name_topic
from .queue import enqueue
from .dialogs import new_topic
from .onboarding import greet
from .access import admin, participant
from .db import engine, one


async def receive(bot, update):
    callback = update.callback_query
    message = callback.message if callback else update.message
    sender = callback.from_user if callback else getattr(message, "from_user", None)
    if not message or not sender or message.chat.type != "private" or message.chat.id != sender.id:
        return
    owner = sender.id
    action = (callback.data or "") if callback else (message.text or "").split(" ")[0]
    if callback:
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
        if (
            message.users_shared
            or action.startswith("access:")
            or action in ("/grant_access", "/revoke_access", "/users")
        ):
            await admin(c, bot, user, message, action)
            return
        thread = message.message_thread_id or 0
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
