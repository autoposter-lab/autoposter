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
