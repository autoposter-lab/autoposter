"""Подключение канала и публикация из личной темы автора."""

import logging
import secrets
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from aiogram import exceptions, types
from aiogram.exceptions import TelegramAPIError
from sqlalchemy.exc import SQLAlchemyError

from .cards import card, clear_actions, dialog_url, plain
from .config import settings
from .db import engine, one, run
from .files import validate_files
from .onboarding import web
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


CHAT_FORMAT = "%d.%m.%Y %H:%M"
ISO_FORMAT = "%Y-%m-%dT%H:%M"


def now():
    return datetime.now(UTC)


def local(value):
    return value.astimezone(ZoneInfo(settings.timezone))


def time_prompt():
    example = local(now() + timedelta(days=1)).strftime(CHAT_FORMAT)
    return f"Укажите будущую дату и время, например {example}. Часовой пояс {settings.timezone}."


def parse_time(value, fmt):
    try:
        dt = datetime.strptime(value, fmt).replace(tzinfo=ZoneInfo(settings.timezone))
        due = dt.astimezone(UTC)
        if due <= now() or local(due).strftime(fmt) != value:
            raise ValueError
        return due
    except (ValueError, OverflowError) as exc:
        raise ValueError(time_prompt()) from exc


async def ask_time(c, bot, d):
    token = f"{d['version']}.date.{secrets.token_urlsafe(12)}"
    await run(c, "UPDATE dialogs SET preview=:t,waiting='date' WHERE id=:id", t=token, id=d["id"])
    markup = buttons(token, [("abort", "Отмена")])
    markup.inline_keyboard.insert(0, [web("Выбрать в календаре", f"?calendar={token}")])
    await tell(bot, d, "Когда отправить пост? " + time_prompt(), markup)


async def waiting_dialog(c, owner, token):
    d = await one(
        c,
        """SELECT * FROM dialogs WHERE owner=:owner AND preview=:token
        AND waiting='date' FOR UPDATE""",
        owner=owner,
        token=token,
    )
    if not d or not token.startswith(f"{d['version']}.date."):
        raise ValueError(STALE)
    return d


async def calendar(c, owner, token):
    user = await active(c, owner)
    d = await waiting_dialog(c, owner, token)
    current = now()
    chosen = d["chosen"]
    return {
        "channel": user["name"],
        "title": plain(d["document"]).strip()[:100],
        "timezone": settings.timezone,
        "now": local(current).strftime(ISO_FORMAT),
        "selected": local(chosen).strftime(ISO_FORMAT) if chosen and chosen > current else None,
    }


async def choose_time(c, bot, owner, token, time: str):
    d = await waiting_dialog(c, owner, token)
    await preview(c, bot, d, parse_time(time, ISO_FORMAT))
    return {"dialog_url": dialog_url(d)}


async def preview(c, bot, d, due=None):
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
    text = f"Канал «{user['name']}»"
    if due:
        step = "time"
        text += f" · {local(due).strftime(CHAT_FORMAT)} · {settings.timezone}"
        options = [("schedule", "Подтвердить"), ("change", "Изменить время"), ("return", "Назад")]
    else:
        step = "view"
        options = [("now", "Сейчас"), ("plan", "Запланировать"), ("back", "Назад")]
    token = f"{d['version']}.{step}.{secrets.token_urlsafe(12)}"
    try:
        await tell(bot, d, text)
        await bot.send_rich_message(
            chat_id=d["owner"],
            message_thread_id=d["thread"] or None,
            rich_message=content,
            reply_markup=buttons(token, options),
        )
    except (exceptions.AiogramError, TimeoutError) as exc:
        # Только показанный пост получает действующие кнопки. Дату можно ввести ещё раз.
        raise ValueError("Не удалось показать пост. Попробуйте ещё раз.") from exc
    await run(
        c,
        "UPDATE dialogs SET preview=:t,chosen=:due,waiting=NULL WHERE id=:id",
        t=token,
        due=due,
        id=d["id"],
    )


async def cancel_time(c, bot, d):
    # Старые кнопки и календарь теряют силу, даже если пост уже нельзя показать.
    await run(
        c, "UPDATE dialogs SET preview=NULL,chosen=NULL,waiting=NULL WHERE id=:id", id=d["id"]
    )
    try:
        await preview(c, bot, d)
    except ValueError as exc:
        raise ValueError(f"Выбор времени отменён. {exc}") from exc


async def confirm(c, bot, d):
    user = await active(c, d["owner"])
    if not user["connected"]:
        raise ValueError("Подключите канал заново.")
    await rights(bot, d["owner"], user["channel"])
    await validate_files(c, d["id"], d["document"], d["attachment_id"])
    if d["chosen"] and d["chosen"] <= now():
        await ask_time(c, bot, d)
        return
    release = await one(
        c,
        """INSERT INTO releases(dialog,channel,version,document,attachment_id,due)
        SELECT id,:channel,version,document,attachment_id,chosen FROM dialogs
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
    await enqueue(c, "release", release["id"], due=d["chosen"])
    await card(c, bot, d)


async def cancel(c, bot, owner, release_id: int):
    d = await one(
        c,
        """SELECT d.* FROM dialogs d JOIN releases r ON r.dialog=d.id
        WHERE r.id=:id AND d.owner=:owner AND r.due IS NOT NULL FOR UPDATE OF d""",
        id=release_id,
        owner=owner,
    )
    if not d:
        raise ValueError("Запланированная публикация не найдена.")
    if not await one(
        c,
        """UPDATE releases SET state='cancelled'
        WHERE id=:id AND state='pending' RETURNING id""",
        id=release_id,
    ):
        raise ValueError("Отправка уже началась или публикация больше не запланирована.")
    # Недоступность чата не должна вернуть отменённую отправку в очередь.
    try:
        await card(c, bot, d)
        await tell(bot, d, "Публикация отменена. Пост сохранён.")
    except (exceptions.AiogramError, TimeoutError):
        logging.getLogger(__name__).warning("Не удалось показать отмену выпуска %s", release_id)


async def handle(c, bot, d, message, action):
    """Вызывается после блокировки автора и диалога в текущей транзакции."""
    key, _, token = action.partition(":")
    if action == "connect":
        await request_channel(c, bot, d)
    elif message.chat_shared:
        await connect(c, bot, d, message.chat_shared)
        if d["return_version"] == d["version"]:
            await preview(c, bot, d)
    elif key == "stop" and token.isdecimal() and 0 < int(token) < 2**63:
        await cancel(c, bot, d["owner"], int(token))
    elif key == "publish":
        if token != f"{d['id']}:{d['version']}":
            raise ValueError(STALE)
        await preview(c, bot, d)
    elif d["waiting"] == "date" and action in {"", "/cancel"}:
        if action == "/cancel" or (message.text or "").strip().casefold() == "отмена":
            await cancel_time(c, bot, d)
        else:
            await preview(c, bot, d, parse_time((message.text or "").strip(), CHAT_FORMAT))
    elif key in {"now", "back", "plan", "schedule", "change", "return", "abort"}:
        if key in {"now", "back", "plan"}:
            step = "view"
        elif key == "abort":
            step = "date"
        else:
            step = "time"
        if token != d["preview"] or not token.startswith(f"{d['version']}.{step}."):
            raise ValueError(STALE)
        if key in {"now", "schedule"}:
            await confirm(c, bot, d)
        elif key in {"plan", "change"}:
            await ask_time(c, bot, d)
        elif key in {"return", "abort"}:
            await clear_actions(bot, d["owner"], message.message_id)
            await cancel_time(c, bot, d)
        else:
            await run(c, "UPDATE dialogs SET preview=NULL WHERE id=:id", id=d["id"])
            await card(c, bot, d, preview_id=message.message_id)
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


def unknown(name):
    return (
        f"Не удалось подтвердить доставку в канал «{name}». "
        "Проверьте канал перед повторной публикацией. Автоматически повторять отправку не буду."
    )


def rejection(exc):
    if isinstance(exc, exceptions.TelegramRetryAfter):
        return f"Telegram ограничил частоту отправок. Подождите {exc.retry_after} с."
    if isinstance(exc, exceptions.TelegramForbiddenError):
        return "Telegram запретил отправку. Проверьте права бота в канале."
    if isinstance(exc, exceptions.TelegramEntityTooLarge):
        return "Telegram отклонил слишком большой файл."
    if isinstance(exc, exceptions.TelegramBadRequest):
        return f"Telegram отклонил пост. {exc.message[:250]}"
    if isinstance(exc, exceptions.TelegramNotFound):
        return "Telegram не нашёл канал."
    return None


async def deliver(bot, release_id: int):
    async with engine.begin() as c:
        user, release = await locked_release(c, release_id)
        if not release or release["state"] not in {"pending", "sending"}:
            return
        if release["due"] and release["due"] > now():
            return
        if release["state"] == "sending":
            # Обработчик был остановлен после фиксации начала вызова. Повторять его нельзя.
            state, reason = "unknown", unknown(user["name"])
        elif not user["active"] or not user["started"]:
            state, reason = "failed", "Нет доступа"
        else:
            try:
                if not user["connected"] or user["channel"] != release["channel"]:
                    raise ValueError("Проверьте подключение канала.")
                await rights(bot, user["id"], release["channel"])
                content = await render(c, {**release, "id": release["dialog"]})
                state, reason = "sending", None
            except ValueError as exc:
                state, reason = "failed", f"Пост не отправлен. {exc}"
        # Сначала фиксируем начало необратимого вызова, чтобы повтор задания его не дублировал.
        await run(
            c,
            "UPDATE releases SET state=:s,attempt=attempt+:n WHERE id=:id",
            s=state,
            n=int(state == "sending"),
            id=release_id,
        )
    if reason:
        await notify(bot, release, reason)
        return

    message = None
    try:
        message = await bot.send_rich_message(chat_id=release["channel"], rich_message=content)
        state = "sent"
        text = f"Пост опубликован в канале «{user['name']}»."
        if url := message.get_url():
            text += f" {url}"
    except (exceptions.AiogramError, TimeoutError, OSError) as exc:
        refusal = rejection(exc)
        state = "failed" if refusal else "unknown"
        text = refusal or unknown(user["name"])

    async with engine.begin() as c:
        user, current = await locked_release(c, release_id)
        if not current:
            return
        await run(
            c,
            "UPDATE releases SET state=:s,message_id=:m WHERE id=:id",
            s=state,
            id=release_id,
            m=message.message_id if message else None,
        )
        if message:
            await run(
                c,
                "UPDATE dialogs SET published=:version,manual=false WHERE id=:id AND version=:version",
                id=release["dialog"],
                version=release["version"],
            )
    if message:
        try:
            await archive(release, message)
        except (SQLAlchemyError, ValueError, RuntimeError, OSError):
            logging.getLogger(__name__).warning(
                "Не удалось добавить отправленный пост в архив, выпуск %s", release_id
            )
            text += " Не удалось обновить архив. Добавьте пост через выгрузку канала."
    await notify(bot, release, text)
