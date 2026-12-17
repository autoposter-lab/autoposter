from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from aiogram import Dispatcher
from aiogram.types import InlineKeyboardMarkup, ReplyKeyboardMarkup, ReplyKeyboardRemove, Update

from src.application.publication import DestinationVerifier, PublicationService
from src.application.models import DraftJob, DraftRequest, JobStatus
from src.application.publication_models import (
    ChannelDestination,
    DeliveryReceipt,
    DestinationError,
    DraftVersion,
    Release,
    ReleaseCard,
    ReleaseChange,
    ReleaseStatus,
    ReviewStatus,
)
from src.bot.telegram import notify_result
from test_telegram import Telegram, message_data


FIRST = ChannelDestination(-100111, "Первый канал")
SECOND = ChannelDestination(-100222, "Второй канал")


class PersonalTelegram(Telegram):
    def __init__(self, service, verifier):
        self.publication_service = service
        self.verifier = verifier
        super().__init__()

    def new_dispatcher(self, build_router):
        dispatcher = Dispatcher()
        dispatcher.include_router(build_router(
            self.service, frozenset({1, 2}),
            publication_service=self.publication_service, destination_verifier=self.verifier,
        ))
        return dispatcher

    async def share(self, request_id, channel_id, editor_id=1):
        update_id = next(self.update_ids)
        message = message_data(update_id, None, editor_id)
        message.pop("text")
        update = Update.model_validate({
            "update_id": update_id,
            "message": {**message, "chat_shared": {
                "request_id": request_id, "chat_id": channel_id, "title": "Непроверенное название",
            }},
        })
        await self.dispatcher.feed_update(self.bot, update)

    async def forward(self, body, origin):
        update_id = next(self.update_ids)
        message = message_data(update_id, body, 1)
        update = Update.model_validate({
            "update_id": update_id,
            "message": {**message, "forward_origin": origin},
        })
        await self.dispatcher.feed_update(self.bot, update)

    def button(self, label):
        for method in reversed(self.session.messages):
            if not isinstance(method.reply_markup, InlineKeyboardMarkup):
                continue
            for row in method.reply_markup.inline_keyboard:
                for button in row:
                    if label in button.text:
                        return button.callback_data
        raise AssertionError(f"Button not found: {label}")

    def request(self):
        keyboard = self.session.messages[-1].reply_markup
        assert isinstance(keyboard, ReplyKeyboardMarkup)
        return keyboard.keyboard[0][0].request_chat


@pytest.fixture
def personal():
    service = AsyncMock(spec=PublicationService)
    verifier = AsyncMock(spec=DestinationVerifier)
    connected = {}
    card = ReleaseCard(27, 1, "Тема", DraftVersion(105, 2, "Текст", ReviewStatus.PASSED))
    service.get_card.side_effect = lambda editor, number: card if (editor, number) == (1, 27) else None
    service.get_destination.side_effect = connected.get

    def connect(editor, destination):
        connected[editor] = destination
        return True

    def disconnect(editor, channel):
        if editor not in connected or connected[editor].id != channel:
            return False
        del connected[editor]
        return True

    service.connect_destination.side_effect = connect
    service.disconnect_destination.side_effect = disconnect
    verifier.verify_destination.side_effect = lambda channel_id, *, editor_id: {
        FIRST.id: FIRST, SECOND.id: SECOND,
    }[channel_id]
    return PersonalTelegram(service, verifier), service, verifier, connected, card


async def test_native_channel_request_and_confirm_are_scoped_to_editor(personal):
    telegram, service, verifier, connected, _ = personal
    await telegram.message("/start")
    await telegram.click(telegram.button("Мои каналы"))
    await telegram.click(telegram.button("Подключить канал"))
    first_request = telegram.request()
    assert first_request.chat_is_channel and first_request.chat_is_created
    rights = first_request.bot_administrator_rights
    assert rights.can_post_messages
    assert rights.can_edit_messages is False and not rights.can_delete_messages

    await telegram.message("/connectchannel", editor_id=2)
    second_request = telegram.request()
    await telegram.share(first_request.request_id, FIRST.id, editor_id=2)
    verifier.verify_destination.assert_not_awaited()

    await telegram.share(first_request.request_id, FIRST.id)
    verifier.verify_destination.assert_awaited_once_with(FIRST.id, editor_id=1)
    assert isinstance(telegram.session.messages[-2].reply_markup, ReplyKeyboardRemove)
    assert "Первый канал" in telegram.session.messages[-1].text
    assert "Непроверенное название" not in telegram.session.messages[-1].text
    first_confirmation = telegram.button("Подтвердить подключение")
    service.connect_destination.assert_not_awaited()
    await telegram.click(first_confirmation, editor_id=2)
    service.connect_destination.assert_not_awaited()
    await telegram.click(first_confirmation)
    service.connect_destination.assert_awaited_once_with(1, FIRST)
    await telegram.click(first_confirmation)
    await telegram.share(first_request.request_id, FIRST.id)
    service.connect_destination.assert_awaited_once()

    await telegram.share(second_request.request_id, SECOND.id, editor_id=2)
    await telegram.click(telegram.button("Подтвердить подключение"), editor_id=2)
    assert connected == {1: FIRST, 2: SECOND}


async def test_channel_connection_checks_rights_again_after_selection(personal):
    telegram, service, verifier, connected, _ = personal
    await telegram.message("/connectchannel")
    await telegram.share(telegram.request().request_id, FIRST.id)
    verifier.verify_destination.side_effect = DestinationError("Боту нужно право публиковать сообщения.")
    await telegram.click(telegram.button("Подтвердить подключение"))
    assert not connected
    service.connect_destination.assert_not_awaited()
    assert "право публиковать" in telegram.session.messages[-1].text


async def test_cancellation_consumes_selection_and_disconnect_requires_confirmation(personal):
    telegram, service, verifier, connected, _ = personal
    connected[1] = FIRST
    await telegram.message("/connectchannel")
    request = telegram.request()
    await telegram.message("/cancel")
    assert isinstance(telegram.session.messages[-1].reply_markup, ReplyKeyboardRemove)
    await telegram.share(request.request_id, SECOND.id)
    verifier.verify_destination.assert_not_awaited()

    await telegram.message("/channels")
    await telegram.click(telegram.button("Отключить канал"))
    confirmation = telegram.button("Подтвердить отключение")
    service.disconnect_destination.assert_not_awaited()
    assert "остановлены" in telegram.session.messages[-1].text
    await telegram.click(confirmation)
    service.disconnect_destination.assert_awaited_once_with(1, FIRST.id)
    assert not connected
    await telegram.click(confirmation)
    service.disconnect_destination.assert_awaited_once()


async def test_preview_uses_connected_channel_and_stale_confirmation_is_rejected(personal):
    telegram, service, _, connected, card = personal
    await telegram.message("/release 27")
    assert "не подключён" in telegram.session.messages[-2].text
    markup = telegram.session.messages[-2].reply_markup
    assert all(button.text != "Запланировать" for row in markup.inline_keyboard for button in row)

    connected[1] = FIRST
    await telegram.message("/release 27")
    await telegram.click(telegram.button("Запланировать"))
    await telegram.message("2099-11-23 18:30 Europe/Moscow")
    assert "Первый канал" in telegram.session.messages[-1].text
    stale = telegram.button("Подтвердить время")
    connected[1] = SECOND
    await telegram.click(stale)
    service.schedule.assert_not_awaited()
    await telegram.message("/cancel")

    await telegram.message("/release 27")
    await telegram.click(telegram.button("Запланировать"))
    await telegram.message("2099-11-23 18:30 Europe/Moscow")
    assert "Второй канал" in telegram.session.messages[-1].text
    service.schedule.return_value = ReleaseChange(card, True)
    await telegram.click(telegram.button("Подтвердить время"))
    service.schedule.assert_awaited_once()
    assert service.schedule.await_args.kwargs == {"channel_id": SECOND.id}


async def test_ready_notification_opens_release_card(personal):
    telegram, _, _, connected, card = personal
    connected[1] = FIRST
    job = DraftJob(
        uuid4(), 1, DraftRequest("Тема", "Читатели", 1, 200), 1, JobStatus.READY,
        draft_number=card.draft_number, text=card.version.text,
    )
    await notify_result(telegram.bot, job, publication_enabled=True)
    await telegram.click(telegram.button("Открыть выпуск"))
    assert "Первый канал" in telegram.session.messages[-2].text


async def test_detached_unknown_release_can_reconcile_only_original_channel(personal):
    telegram, service, _, connected, card = personal
    connected[1] = SECOND
    scheduled = datetime(2026, 11, 23, 15, 30, tzinfo=UTC)
    release = Release(FIRST.id, 12, ReleaseStatus.UNKNOWN, scheduled, "Europe/Moscow")
    service.get_card.side_effect = None
    service.get_card.return_value = replace(card, release=release)
    await telegram.message("/release 27")
    assert str(FIRST.id) in telegram.session.messages[-2].text
    assert str(SECOND.id) not in telegram.session.messages[-2].text
    await telegram.click(telegram.button("Подтвердить опубликованное сообщение"))
    wrong_origin = {
        "type": "channel", "date": scheduled, "chat": {"id": SECOND.id, "type": "channel"}, "message_id": 34,
    }
    await telegram.forward(card.version.text, wrong_origin)
    service.reconcile.assert_not_awaited()
    origin = {**wrong_origin, "chat": {"id": FIRST.id, "type": "channel"}}
    service.reconcile.return_value = ReleaseChange(card, True)
    await telegram.forward(card.version.text, origin)
    service.reconcile.assert_awaited_once_with(1, 27, 12, DeliveryReceipt(FIRST.id, 34, scheduled), card.version.text)
