from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.types import BotCommand, BotDescription, MenuButtonCommands, MenuButtonWebApp, User
from starlette.datastructures import State

from src.config import settings
from src.main import app, health
from src.onboarding import COMMANDS, DESCRIPTION


async def test_health(db):
    assert await health() == {"ok": True}


@pytest.fixture
def bot(monkeypatch):
    client = AsyncMock(spec=Bot)
    client.get_me.return_value = User(
        id=1, is_bot=True, first_name="Test", username="test_bot", has_topics_enabled=False
    )
    client.get_my_commands.return_value = []
    client.get_my_description.return_value = BotDescription(description="")
    client.get_chat_menu_button.return_value = MenuButtonCommands()
    monkeypatch.setattr(settings, "url", "https://test.example")
    monkeypatch.setattr(settings, "username", "test_bot")
    monkeypatch.setattr(app, "state", State({"bot": client}))
    return client


async def test_bot_setup_once(bot):
    async with app.router.lifespan_context(app):
        bot.assert_awaited_once()
        method = bot.await_args.args[0]
        assert method.__api_method__ == "setMySettings"
        assert method.model_dump() == {"has_topics_enabled": True}
        bot.set_my_description.assert_awaited_once_with(description=DESCRIPTION)
        bot.set_my_commands.assert_awaited_once_with(commands=COMMANDS)
        assert [c.command for c in COMMANDS] == ["start", "new", "post", "cancel", "help", "reset"]
        menu = bot.set_chat_menu_button.await_args.kwargs["menu_button"]
        assert menu.text == "Мои посты" and menu.web_app.url == settings.url
        bot.set_webhook.assert_not_awaited()

    bot.reset_mock()
    bot.get_me.return_value = bot.get_me.return_value.model_copy(
        update={"has_topics_enabled": True}
    )
    bot.get_my_description.return_value = BotDescription(description=DESCRIPTION)
    bot.get_my_commands.return_value = [
        BotCommand.model_validate(c.model_dump(), context={"bot": bot}) for c in COMMANDS
    ]
    bot.get_chat_menu_button.return_value = MenuButtonWebApp.model_validate(
        {"text": "Мои посты", "web_app": {"url": settings.url + "/"}}, context={"bot": bot}
    )
    async with app.router.lifespan_context(app):
        bot.get_me.assert_awaited_once()
        bot.assert_not_awaited()
        bot.set_my_description.assert_not_awaited()
        bot.set_my_commands.assert_not_awaited()
        bot.set_chat_menu_button.assert_not_awaited()
        bot.set_webhook.assert_not_awaited()

    settings.url = "https://new.example"
    async with app.router.lifespan_context(app):
        bot.set_chat_menu_button.assert_awaited_once()
        assert bot.set_chat_menu_button.await_args.kwargs["menu_button"].web_app.url == settings.url
        bot.assert_not_awaited()


async def test_wrong_bot_is_not_modified(bot, monkeypatch):
    monkeypatch.setattr(settings, "username", "another_bot")
    with pytest.raises(RuntimeError, match="AP_USERNAME"):
        async with app.router.lifespan_context(app):
            pytest.fail("Запущен чужой бот")
    bot.assert_not_awaited()
    bot.set_my_description.assert_not_awaited()
    bot.set_my_commands.assert_not_awaited()
    bot.set_chat_menu_button.assert_not_awaited()


async def test_start_without_token(monkeypatch):
    monkeypatch.setattr(app, "state", State({"bot": None}))
    async with app.router.lifespan_context(app):
        assert app.state.bot is None
