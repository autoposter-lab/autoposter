import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from getpass import getpass

from aiogram import Bot
from aiogram.types import Update


@asynccontextmanager
async def live_bot(username: str) -> AsyncIterator[Bot]:
    if not sys.stdin.isatty():
        raise SystemExit("Для ручного запуска нужен терминал.")
    async with Bot(getpass("Токен тестового бота: ")) as bot:
        if (await bot.me()).username != username:
            raise SystemExit("Имя тестового бота не совпало.")
        if (await bot.get_webhook_info()).url:
            raise SystemExit("У бота активен webhook. Возьмите отдельного бота.")
        yield bot


async def updates(bot: Bot) -> AsyncIterator[Update]:
    offset = None
    while True:
        batch = await bot.get_updates(offset=offset, timeout=10, allowed_updates=[])
        for update in batch:
            offset = update.update_id + 1
            yield update
