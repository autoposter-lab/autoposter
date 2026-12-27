from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import types

from src import publishing as pub
from src.db import one, run


@pytest.fixture
def bot():
    bot = AsyncMock()
    bot.id = 7
    bot.get_chat_member.return_value = SimpleNamespace(
        status="administrator", can_post_messages=True
    )
    bot.get_chat.return_value = types.Chat(type="channel", id=-1000000000015, title="Новости")
    return bot


@pytest.fixture
async def dialog(db):
    async with db.begin() as c:
        await run(c, "INSERT INTO users (id,started) VALUES (42,true)")
        d = await one(c, "INSERT INTO dialogs(owner,thread,title) VALUES(42,5,'Отчёт') RETURNING *")
        return d["id"]


async def load(c, dialog):
    return await one(c, "SELECT * FROM dialogs WHERE id=:id FOR UPDATE", id=dialog)


async def select(c, bot, dialog, channel=-1000000000015):
    await pub.handle(c, bot, await load(c, dialog), None, "connect")
    args = bot.send_message.await_args
    assert "/reset" in args.args[1]
    key = args.kwargs["reply_markup"].keyboard[0][0]
    assert key.request_chat.chat_is_channel
    shared = types.ChatShared(request_id=key.request_chat.request_id, chat_id=channel)
    await pub.handle(c, bot, await load(c, dialog), SimpleNamespace(chat_shared=shared), "")
    return shared


async def test_channel_binding(db, dialog, bot):
    async with db.begin() as c:
        shared = await select(c, bot, dialog)
        assert bot.send_message.await_args_list[-2].kwargs["reply_markup"].remove_keyboard
        with pytest.raises(ValueError, match="заново"):
            await pub.connect(c, bot, await load(c, dialog), shared)
        await select(c, bot, dialog)
        with pytest.raises(ValueError, match="Новости"):
            await select(c, bot, dialog, channel=-1000000000016)
        assert (await one(c, "SELECT channel FROM users"))["channel"] == -1000000000015


@pytest.mark.parametrize(
    "role,allowed", [("creator", True), ("administrator", True), ("member", False)]
)
async def test_author_permissions(bot, role, allowed):
    bot.get_chat_member.side_effect = [
        bot.get_chat_member.return_value,
        SimpleNamespace(status=role, can_post_messages=True),
    ]
    if allowed:
        await pub.rights(bot, 42, -15)
    else:
        with pytest.raises(ValueError, match="автора"):
            await pub.rights(bot, 42, -15)


async def test_bot_cannot_post(bot):
    bot.get_chat_member.return_value.can_post_messages = False
    with pytest.raises(ValueError, match="бота"):
        await pub.rights(bot, 42, -15)
