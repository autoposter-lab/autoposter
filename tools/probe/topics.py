import argparse
import asyncio
import secrets
from urllib.parse import urlencode, urlsplit

from aiogram import Bot, types

from .common import live_bot, updates


async def check_topics(bot: Bot, author: int, page: str) -> None:
    me = await bot.me()
    if not me.has_topics_enabled:
        raise SystemExit("Включите темы личного чата в @BotFather.")

    for name in ("Тест графиков", "Тест отчёта"):
        topic = await bot.create_forum_topic(chat_id=author, name=name)
        thread = topic.message_thread_id
        query = urlencode({"bot": me.username, "topic": thread})
        button = types.InlineKeyboardButton(
            text="Открыть Mini App", web_app=types.WebAppInfo(url=f"{page}?{query}")
        )
        sent = await bot.send_message(
            chat_id=author,
            message_thread_id=thread,
            text=name,
            reply_markup=types.InlineKeyboardMarkup(inline_keyboard=[[button]]),
        )
        if sent.message_thread_id != thread:
            raise SystemExit("Номер темы в ответе не совпал.")
        print(name, "message_thread_id =", thread)


async def check_selection(bot: Bot, author: int) -> None:
    key = secrets.randbits(30)
    user = types.KeyboardButton(
        text="Выбрать пользователя",
        request_users=types.KeyboardButtonRequestUsers(request_id=key, user_is_bot=False),
    )
    channel = types.KeyboardButton(
        text="Выбрать канал",
        request_chat=types.KeyboardButtonRequestChat(request_id=key + 1, chat_is_channel=True),
    )
    await bot.send_message(
        chat_id=author,
        text="Выберите тестового пользователя и канал.",
        reply_markup=types.ReplyKeyboardMarkup(keyboard=[[user], [channel]], resize_keyboard=True),
    )
    pending = {"users_shared", "chat_shared"}
    async for update in updates(bot):
        msg = update.message
        if not msg or msg.chat.id != author or not msg.from_user or msg.from_user.id != author:
            continue
        if (
            msg.users_shared
            and msg.users_shared.request_id == key
            and len(msg.users_shared.users) == 1
        ):
            print("Получен users_shared")
            pending.discard("users_shared")
        if msg.chat_shared and msg.chat_shared.request_id == key + 1:
            print("Получен chat_shared, chat_id =", msg.chat_shared.chat_id)
            pending.discard("chat_shared")
        if not pending:
            break
    await bot.send_message(
        chat_id=author,
        text="Оба ответа получены.",
        reply_markup=types.ReplyKeyboardRemove(remove_keyboard=True),
    )


async def main() -> None:
    parser = argparse.ArgumentParser(description="Создать две темы и проверить кнопки.")
    parser.add_argument("--live", required=True, metavar="TEST_BOT_USERNAME")
    parser.add_argument("--author", type=int, required=True)
    parser.add_argument("--page", required=True)
    args = parser.parse_args()
    page = urlsplit(args.page)
    if page.scheme != "https" or not page.hostname or page.query or page.fragment:
        parser.error("Нужен HTTPS-адрес страницы без параметров и фрагмента.")
    if args.author <= 0:
        parser.error("Нужен положительный номер пользователя.")
    async with live_bot(args.live) as bot:
        await check_topics(bot, args.author, args.page)
        await check_selection(bot, args.author)


if __name__ == "__main__":
    asyncio.run(main())
