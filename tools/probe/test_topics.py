from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, types

from . import topics


async def test_two_links_point_to_their_own_topics():
    bot = AsyncMock(spec=Bot)
    bot.me.return_value = types.User(
        id=7, first_name="Test", is_bot=True, username="demo_bot", has_topics_enabled=True
    )
    bot.create_forum_topic.side_effect = [
        types.ForumTopic(message_thread_id=i, name="Test", icon_color=1) for i in [3, 5]
    ]
    bot.send_message.side_effect = [
        types.Message(
            message_id=i + 1,
            message_thread_id=i,
            date=datetime.fromtimestamp(1, UTC),
            chat=types.Chat(id=42, type="private"),
        )
        for i in [3, 5]
    ]
    await topics.check_topics(bot, 42, "https://example.org/return.html")
    for call, thread in zip(bot.send_message.await_args_list, (3, 5), strict=True):
        assert call.kwargs["message_thread_id"] == thread
        button = call.kwargs["reply_markup"].inline_keyboard[0][0]
        assert button.web_app.url == f"https://example.org/return.html?bot=demo_bot&topic={thread}"


async def test_disabled_topics_stop_before_sending():
    bot = AsyncMock(spec=Bot)
    bot.me.return_value.has_topics_enabled = False
    with pytest.raises(SystemExit, match="BotFather"):
        await topics.check_topics(bot, 42, "https://example.org")
    bot.create_forum_topic.assert_not_awaited()


async def test_selection_only_accepts_current_requests_from_author(monkeypatch, capsys):
    monkeypatch.setattr(topics.secrets, "randbits", lambda _: 70)
    bot = AsyncMock(spec=Bot)

    def event(author, **payload):
        message = types.Message(
            message_id=1,
            date=datetime.fromtimestamp(1, UTC),
            chat=types.Chat(id=author, type="private"),
            from_user=types.User(id=author, is_bot=False, first_name="Test"),
            **payload,
        )
        return types.Update(update_id=1, message=message)

    bot.get_updates.return_value = [
        event(3, chat_shared={"request_id": 71, "chat_id": -10}),
        event(42, chat_shared={"request_id": 1, "chat_id": -11}),
        event(42, users_shared={"request_id": 70, "users": [{"user_id": 9}]}),
        event(42, chat_shared={"request_id": 71, "chat_id": -12}),
    ]
    await topics.check_selection(bot, 42)
    assert capsys.readouterr().out.splitlines() == [
        "Получен users_shared",
        "Получен chat_shared, chat_id = -12",
    ]
    assert bot.send_message.await_args.kwargs["reply_markup"].remove_keyboard
