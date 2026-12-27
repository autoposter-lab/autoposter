"""Подключение канала и публикация из личной темы автора."""

import secrets

from aiogram import types
from aiogram.exceptions import TelegramAPIError

from .cards import card
from .db import engine, one, run
from .queue import enqueue
from .rich import render

STALE = "Предпросмотр устарел. Проверьте обновлённый пост."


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


async def request_channel(c, bot, d, resume=False):
    request = secrets.randbits(31)
    await run(
        c,
        "UPDATE dialogs SET channel_request=:r, return_version=:v WHERE id=:id",
        r=request,
        v=d["version"] if resume else None,
        id=d["id"],
    )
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
    await run(
        c, "UPDATE dialogs SET channel_request=NULL, return_version=NULL WHERE id=:id", id=d["id"]
    )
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


def buttons(token, options):
    return types.InlineKeyboardMarkup(
        inline_keyboard=[
            [
                types.InlineKeyboardButton(text=text, callback_data=f"{key}:{token}")
                for key, text in options
            ]
        ]
    )


async def active(c, owner):
    user = await one(c, "SELECT * FROM users WHERE id=:owner AND active AND started", owner=owner)
    if not user:
        raise ValueError("Нет доступа")
    return user


async def preview(c, bot, d):
    content = await render(c, d)
    if await one(
        c, "SELECT id FROM releases WHERE dialog=:id AND state IN ('pending','sending')", id=d["id"]
    ):
        raise ValueError("Публикация уже подтверждена.")
    user = await active(c, d["owner"])
    if not user["connected"]:
        await request_channel(c, bot, d, resume=True)
        return
    await rights(bot, d["owner"], user["channel"])
    token = f"{d['version']}.view.{secrets.token_urlsafe(12)}"
    await tell(bot, d, f"Канал «{user['name']}»")
    await bot.send_rich_message(
        chat_id=d["owner"],
        message_thread_id=d["thread"] or None,
        rich_message=content,
        reply_markup=buttons(token, [("now", "Сейчас"), ("back", "Назад")]),
    )
    await run(
        c,
        "UPDATE dialogs SET preview=:t,chosen=NULL,waiting=NULL WHERE id=:id",
        t=token,
        id=d["id"],
    )


async def confirm(c, bot, d):
    user = await active(c, d["owner"])
    if not user["connected"]:
        raise ValueError("Подключите канал заново.")
    await rights(bot, d["owner"], user["channel"])
    await render(c, d)
    release = await one(
        c,
        """INSERT INTO releases(dialog,channel,version,document,attachment_id)
        SELECT id,:channel,version,document,attachment_id FROM dialogs
        WHERE id=:id AND preview=:token AND version=:v
        ON CONFLICT DO NOTHING RETURNING id""",
        id=d["id"],
        channel=user["channel"],
        token=d["preview"],
        v=d["version"],
    )
    if not release:
        raise ValueError(STALE)
    await run(
        c, "UPDATE dialogs SET preview=NULL,chosen=NULL,waiting=NULL WHERE id=:id", id=d["id"]
    )
    await enqueue(c, "release", release["id"])
    await card(c, bot, d)


async def handle(c, bot, d, message, action):
    """Вызывается после блокировки автора и диалога в текущей транзакции."""
    key, _, token = action.partition(":")
    if action == "connect":
        await request_channel(c, bot, d)
    elif message.chat_shared:
        await connect(c, bot, d, message.chat_shared)
        if d["return_version"] == d["version"]:
            await preview(c, bot, d)
    elif key == "publish":
        if token != f"{d['id']}:{d['version']}":
            raise ValueError(STALE)
        await preview(c, bot, d)
    elif key in {"now", "back"}:
        if token != d["preview"] or not token.startswith(f"{d['version']}.view."):
            raise ValueError(STALE)
        if key == "now":
            await confirm(c, bot, d)
        else:
            await run(c, "UPDATE dialogs SET preview=NULL WHERE id=:id", id=d["id"])
            await card(c, bot, d)
    else:
        return False
    return True


async def locked_release(c, release_id):
    # Соблюдаем тот же порядок блокировок, что при подтверждении и отмене.
    user = await one(
        c,
        """SELECT u.* FROM users u JOIN dialogs d ON d.owner=u.id
        JOIN releases r ON r.dialog=d.id WHERE r.id=:id FOR UPDATE OF u""",
        id=release_id,
    )
    if not user:
        return None, None
    release = await one(
        c,
        """SELECT r.*,d.owner,d.thread FROM dialogs d JOIN releases r
        ON r.dialog=d.id WHERE r.id=:id FOR UPDATE OF d,r""",
        id=release_id,
    )
    return user, release


async def notify(bot, release, text):
    async with engine.begin() as c:
        user, current = await locked_release(c, release["id"])
        if not current or not user["active"] or not user["started"]:
            return
        d = await one(c, "SELECT * FROM dialogs WHERE id=:id", id=release["dialog"])
        await card(c, bot, d)
        try:
            await tell(bot, d, text)
        except (TelegramAPIError, TimeoutError):
            return


async def archive(release, message):
    from .archive import sent

    async with engine.begin() as c:
        user, current = await locked_release(c, release["id"])
        if current and user["active"] and user["started"]:
            await sent(c, user["id"], message)


async def deliver(bot, release_id: int):
    async with engine.begin() as c:
        user, release = await locked_release(c, release_id)
        if not release or release["state"] != "pending":
            return
        if not user["active"] or not user["started"]:
            await run(c, "UPDATE releases SET state='failed' WHERE id=:id", id=release_id)
            return
        try:
            if not user["connected"] or user["channel"] != release["channel"]:
                raise ValueError("Проверьте подключение канала.")
            await rights(bot, user["id"], release["channel"])
            content = await render(c, {**release, "id": release["dialog"]})
        except ValueError as exc:
            await run(c, "UPDATE releases SET state='failed' WHERE id=:id", id=release_id)
            await tell(bot, release, f"Пост не отправлен. {exc}")
            return

        # Сначала фиксируем начало необратимого вызова, чтобы повтор задания его не дублировал.
        await run(
            c, "UPDATE releases SET state='sending',attempt=attempt+1 WHERE id=:id", id=release_id
        )

    message = await bot.send_rich_message(chat_id=release["channel"], rich_message=content)
    async with engine.begin() as c:
        user, current = await locked_release(c, release_id)
        if not current:
            return
        await run(
            c,
            "UPDATE releases SET state='sent',message_id=:m WHERE id=:id",
            id=release_id,
            m=message.message_id,
        )
        await run(
            c,
            "UPDATE dialogs SET published=:version WHERE id=:id",
            id=release["dialog"],
            version=release["version"],
        )
    url = message.get_url()
    text = f"Пост опубликован в канале «{user['name']}»."
    await notify(bot, release, f"{text} {url}" if url else text)
    await archive(release, message)
