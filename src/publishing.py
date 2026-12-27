"""Подключение канала и публикация из личной темы автора."""

import secrets

from aiogram import types
from aiogram.exceptions import TelegramAPIError

from .db import one, run


async def rights(bot, owner, channel):
    for member_id, role in [(bot.id, "бота"), (owner, "автора")]:
        reason = f"Проверьте право {role} публиковать сообщения в канале."
        try:
            member = await bot.get_chat_member(chat_id=channel, user_id=member_id)
        except (TelegramAPIError, TimeoutError) as exc:
            raise ValueError(reason) from exc
        if member.status != "creator" and not (
            member.status == "administrator" and member.can_post_messages
        ):
            raise ValueError(reason)


async def tell(bot, d, text, markup=None):
    await bot.send_message(
        d["owner"], text, message_thread_id=d["thread"] or None, reply_markup=markup
    )


async def request_channel(c, bot, d):
    request = secrets.randbits(31)
    await run(c, "UPDATE dialogs SET channel_request=:r WHERE id=:id", r=request, id=d["id"])
    key = types.KeyboardButton(
        text="Выбрать канал",
        request_chat=types.KeyboardButtonRequestChat(request_id=request, chat_is_channel=True),
    )
    await tell(
        bot,
        d,
        "Выберите канал, где вы владелец или администратор с правом публикации. "
        "Добавьте бота и разрешите ему публиковать. Бот будет сохранять новые посты "
        "и правки в вашем архиве. После привязки для смены канала понадобится "
        "полный сброс данных через /reset.",
        types.ReplyKeyboardMarkup(keyboard=[[key]], resize_keyboard=True, one_time_keyboard=True),
    )


async def connect(c, bot, d, shared):
    if shared.request_id != d["channel_request"]:
        raise ValueError("Выберите канал заново.")
    await run(c, "UPDATE dialogs SET channel_request=NULL WHERE id=:id", id=d["id"])
    await tell(bot, d, "Проверяю права.", types.ReplyKeyboardRemove())
    owner, channel = d["owner"], shared.chat_id
    user = await one(c, "SELECT channel,name FROM users WHERE id=:id", id=owner)
    if user["channel"] and user["channel"] != channel:
        raise ValueError(
            f"Уже привязан канал «{user['name']}». Для смены нужен полный сброс /reset."
        )
    await rights(bot, owner, channel)
    try:
        info = await bot.get_chat(channel)
    except (TelegramAPIError, TimeoutError) as exc:
        raise ValueError("Не удалось получить сведения о канале.") from exc
    if info.type != "channel" or info.id != channel:
        raise ValueError("Выберите канал.")
    await run(
        c,
        """UPDATE users SET channel=:channel, name=:name, connected=coalesce(connected,now())
              WHERE id=:owner""",
        channel=channel,
        name=info.title,
        owner=owner,
    )
    await tell(bot, d, f"Канал «{info.title}» подключён. Можно публиковать.")


async def handle(c, bot, d, message, action):
    """Вызывается после блокировки автора и диалога в текущей транзакции."""
    if action == "connect":
        await request_channel(c, bot, d)
    elif message.chat_shared:
        await connect(c, bot, d, message.chat_shared)
    else:
        return False
    return True


async def preview(c, bot, d):
    from .rich import render

    content = await render(c, d)
    await bot.send_rich_message(
        chat_id=d["owner"], message_thread_id=d["thread"] or None, rich_message=content
    )
