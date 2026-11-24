from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from aiogram import Dispatcher
from aiogram.types import Update

from src.application.grounding_models import GroundingReport, MaterialSet, SourceFragment
from src.application.models import DraftJob, DraftRequest, JobStatus
from src.application.publication import PublicationService
from src.application.publication_models import (
    ChannelDestination, DeliveryReceipt, DraftVersion, Release, ReleaseCard, ReleaseChange, ReleaseStatus, ReviewStatus,
)
from src.bot.telegram import build_router
from src.bot.telegram.publication import notify_release
from test_telegram import Telegram, message_data


CHANNEL_ID = -100123


class PublicationTelegram(Telegram):
    def __init__(self, service, destination):
        self.publication_service = service
        self.destination = destination
        super().__init__()

    def new_dispatcher(self, build_router, *, storage=None):
        dispatcher = Dispatcher(storage=storage)
        dispatcher.include_router(build_router(
            self.service, frozenset({1, 2}),
            publication_service=self.publication_service, destination=self.destination,
        ))
        return dispatcher

    async def forward(self, body, origin):
        update_id = next(self.update_ids)
        message = message_data(update_id, body, 1)
        update = Update.model_validate({
            'update_id': update_id, 'message': {**message, 'forward_origin': origin},
        })
        await self.dispatcher.feed_update(self.bot, update)


@pytest.fixture
def publication():
    service = AsyncMock(spec=PublicationService)
    card = ReleaseCard(27, 1, 'Тема <тест>', DraftVersion(105, 2, 'Текст <тест>😀', ReviewStatus.PASSED))
    service.list_cards.side_effect = lambda editor_id: [card] if editor_id == 1 else []
    service.get_card.side_effect = lambda editor_id, number: card if (editor_id, number) == (1, 27) else None
    destination = ChannelDestination(CHANNEL_ID, 'Тестовый канал')
    return PublicationTelegram(service, destination), service, card


async def test_release_is_available_only_when_configured(publication):
    disabled = Telegram()
    await disabled.message('/help')
    assert '/release' not in disabled.session.messages[-1].text
    await disabled.message('/release')
    assert len(disabled.session.messages) == 1

    telegram, _, _ = publication
    await telegram.message('/help')
    assert '/release' in telegram.session.messages[-1].text


async def test_release_list_open_and_refresh_show_only_the_editors_exact_plain_text(publication):
    telegram, service, card = publication
    await telegram.message('/release', editor_id=2)
    assert 'Тема' not in telegram.session.messages[-1].text
    await telegram.message('/release')
    assert '№27' in telegram.session.messages[-1].text
    assert 'расписани' in telegram.session.messages[-1].text.lower()
    open_card = telegram.button('Открыть №27')
    await telegram.click(open_card, editor_id=2)
    assert all(message.text != card.version.text for message in telegram.session.messages)
    await telegram.click(open_card)
    assert any(
        message.text == card.version.text and message.parse_mode is None for message in telegram.session.messages
    )
    assert any('Версия №2' in message.text for message in telegram.session.messages)
    assert any('Тестовый канал' in message.text for message in telegram.session.messages)
    await telegram.click(telegram.button('Обновить статус'))
    assert service.get_card.await_args.args == (1, 27)
    before = len(telegram.session.messages)
    await telegram.message('/release 27', editor_id=3)
    await telegram.click(open_card, chat_type='supergroup')
    assert len(telegram.session.messages) == before


async def test_schedule_confirms_one_current_preview_and_preserves_a_new_edit_form(publication):
    telegram, service, card = publication
    await telegram.message('/release 27')
    schedule = telegram.button('Запланировать')
    await telegram.click(schedule)
    await telegram.message('2099-03-29 02:30 Europe/Berlin')
    assert telegram.session.messages[-1].reply_markup is None
    assert 'перевода часов' in telegram.session.messages[-1].text
    await telegram.message('2099-11-23 18:30 Europe/Moscow')
    first_confirmation = telegram.button('Подтвердить время')
    preview = telegram.session.messages[-1].text
    assert all(value in preview for value in ('Тестовый канал', '2099-11-23 18:30', 'Europe/Moscow', '+03:00'))
    service.schedule.assert_not_awaited()

    await telegram.message('/cancel')
    await telegram.click(schedule)
    await telegram.message('2099-11-24 18:30 Europe/Moscow')
    second_confirmation = telegram.button('Подтвердить время')
    assert first_confirmation != second_confirmation
    await telegram.click(first_confirmation)
    service.schedule.assert_not_awaited()

    scheduled_at = datetime(2099, 11, 24, 15, 30, tzinfo=UTC)
    scheduled = replace(card, release=Release(CHANNEL_ID, 1, ReleaseStatus.SCHEDULED, scheduled_at, 'Europe/Moscow'))
    service.schedule.return_value = ReleaseChange(scheduled, True)
    await telegram.click(second_confirmation)
    service.schedule.assert_awaited_once()
    assert service.schedule.await_args.args[:6] == (1, 27, 105, 0, scheduled_at, 'Europe/Moscow')
    assert service.schedule.await_args.args[6].tzinfo is UTC

    service.get_card.side_effect = None
    service.get_card.return_value = scheduled
    await telegram.click(telegram.button('Редактировать текст'))
    await telegram.click(second_confirmation)
    updated = replace(card.version, id=106, number=3, text='Правка <без HTML>')
    service.edit.return_value = ReleaseChange(replace(scheduled, version=updated), True)
    await telegram.message(updated.text)
    service.edit.assert_awaited_once_with(1, 27, 105, updated.text)
    assert telegram.session.messages[-1].text == updated.text
    service.schedule.assert_awaited_once()


async def test_stale_action_preserves_open_draft_form(publication):
    telegram, service, card = publication
    await telegram.message('/release 27')
    edit = telegram.button('Редактировать текст')
    service.get_card.side_effect = None
    service.get_card.return_value = replace(card, version=replace(card.version, id=106, number=3))

    await telegram.message('/newpost')
    await telegram.message('Новая тема')
    await telegram.click(edit)
    await telegram.message('Новые читатели')
    await telegram.message('100-200')
    preview = telegram.session.messages[-1].text
    assert 'Новая тема' in preview and 'Новые читатели' in preview
    service.edit.assert_not_awaited()


async def test_reschedule_cancel_and_retry_are_bound_to_current_version_and_revision(publication):
    telegram, service, card = publication
    scheduled_at = datetime(2099, 11, 23, 15, 30, tzinfo=UTC)
    scheduled = replace(card, release=Release(CHANNEL_ID, 7, ReleaseStatus.SCHEDULED, scheduled_at, 'Europe/Moscow'))
    service.get_card.side_effect = None
    service.get_card.return_value = scheduled
    await telegram.message('/release 27')
    cancel = telegram.button('Отменить публикацию')
    await telegram.click(telegram.button('Перенести'))
    await telegram.message('2099-11-24 18:30 Europe/Moscow')
    moved = replace(scheduled, release=replace(scheduled.release, revision=8,
                                               scheduled_at=datetime(2099, 11, 24, 15, 30, tzinfo=UTC)))
    service.schedule.return_value = ReleaseChange(moved, True)
    await telegram.click(telegram.button('Подтвердить время'))
    assert service.schedule.await_args.args[:4] == (1, 27, 105, 7)

    service.get_card.return_value = moved
    cancelled = replace(moved, release=replace(moved.release, status=ReleaseStatus.CANCELLED))
    service.cancel.return_value = ReleaseChange(cancelled, True)
    await telegram.click(cancel)
    service.cancel.assert_not_awaited()
    await telegram.click(telegram.button('Отменить публикацию'))
    service.cancel.assert_awaited_once_with(1, 27, 105, 8)

    failed = replace(moved, release=replace(moved.release, revision=9, status=ReleaseStatus.FAILED, error='Нет прав.'))
    service.get_card.return_value = failed
    service.retry.return_value = ReleaseChange(moved, True)
    await telegram.message('/release 27')
    assert any('Нет прав.' in message.text for message in telegram.session.messages)
    await telegram.click(telegram.button('Повторить отправку'))
    service.retry.assert_awaited_once()
    assert service.retry.await_args.args[:4] == (1, 27, 105, 9)


async def test_cancel_from_old_channel_cannot_cancel_matching_release_in_new_channel(publication):
    telegram, service, card = publication
    scheduled = datetime(2099, 11, 23, 15, 30, tzinfo=UTC)
    release = Release(CHANNEL_ID, 7, ReleaseStatus.SCHEDULED, scheduled, 'Europe/Moscow')
    service.get_card.side_effect = None
    service.get_card.return_value = replace(card, release=release)
    await telegram.message('/release 27')
    old_cancel = telegram.button('Отменить публикацию')

    telegram.destination = ChannelDestination(-100987, 'Новый тестовый канал')
    telegram.dispatcher = telegram.new_dispatcher(build_router)
    current = replace(card, release=replace(release, channel_id=telegram.destination.id))
    service.get_card.return_value = current
    service.cancel.return_value = ReleaseChange(current, True)
    await telegram.click(old_cancel)
    service.cancel.assert_not_awaited()

    await telegram.message('/release 27')
    await telegram.click(telegram.button('Отменить публикацию'))
    service.cancel.assert_awaited_once_with(1, 27, 105, 7)


async def test_schedule_preview_cannot_confirm_after_destination_changes_with_form_retained(publication):
    telegram, service, card = publication
    await telegram.message('/release 27')
    await telegram.click(telegram.button('Запланировать'))
    await telegram.message('2099-11-23 18:30 Europe/Moscow')
    old_confirmation = telegram.button('Подтвердить время')

    telegram.destination = ChannelDestination(-100987, 'Новый тестовый канал')
    telegram.dispatcher = telegram.new_dispatcher(build_router, storage=telegram.dispatcher.storage)
    service.schedule.return_value = ReleaseChange(card, True)
    await telegram.click(old_confirmation)
    service.schedule.assert_not_awaited()


async def test_unknown_release_reconciles_using_original_channel_metadata(publication):
    telegram, service, card = publication
    scheduled = datetime(2026, 11, 23, 15, 30, tzinfo=UTC)
    sent = datetime(2026, 11, 23, 15, 31, 5, tzinfo=UTC)
    release = Release(CHANNEL_ID, 12, ReleaseStatus.UNKNOWN, scheduled, 'Europe/Moscow')
    service.get_card.side_effect = None
    service.get_card.return_value = replace(card, release=release)

    await telegram.message('/release 27')
    assert not {'Повторить отправку', 'Запланировать', 'Перенести'} & {
        button.text for message in telegram.session.messages if message.reply_markup
        for row in message.reply_markup.inline_keyboard for button in row
    }
    await telegram.click(telegram.button('Подтвердить опубликованное сообщение'))
    await telegram.message(card.version.text)
    await telegram.forward(card.version.text, {'type': 'hidden_user', 'date': sent, 'sender_user_name': 'Канал'})
    await telegram.forward(card.version.text, {
        'type': 'channel', 'date': sent, 'chat': {'id': -100321, 'type': 'channel'}, 'message_id': 34,
    })
    service.reconcile.assert_not_awaited()
    origin = {'type': 'channel', 'date': sent, 'chat': {'id': CHANNEL_ID, 'type': 'channel'}, 'message_id': 34}
    published = replace(release, status=ReleaseStatus.PUBLISHED, sent_at=sent, message_id=34, sent_version_id=105)
    service.reconcile.return_value = ReleaseChange(replace(card, release=published), True)
    await telegram.forward(card.version.text, origin)
    service.reconcile.assert_awaited_once_with(1, 27, 12, DeliveryReceipt(CHANNEL_ID, 34, sent), card.version.text)
    summary = '\n'.join(message.text for message in telegram.session.messages)
    assert '2026-11-23 18:31:05' in summary
    assert '65 с' in summary
    assert str(CHANNEL_ID) in summary and '34' in summary


async def test_ready_draft_opens_release_from_its_own_card(publication):
    telegram, _, card = publication
    draft = DraftJob(uuid4(), 1, DraftRequest('Тема', 'Читатели', 1, 200), 1,
                     JobStatus.READY, draft_number=card.draft_number, text='Первый текст')
    telegram.repository.jobs[1, draft.id] = draft
    await telegram.message('/drafts')
    await telegram.click(telegram.button('Открыть'))
    await telegram.click(telegram.button('Открыть выпуск'))
    assert telegram.session.messages[-1].text == card.version.text


async def test_card_keeps_report_separate_and_notification_shows_safe_retry_deadline(publication):
    telegram, service, card = publication
    draft_number = 9_223_372_036_854_775_807
    telegram.destination = ChannelDestination(-9_223_372_036_854_775_808, 'Тестовый канал')
    telegram.dispatcher = telegram.new_dispatcher(build_router)
    version = replace(
        card.version, id=draft_number,
        report=GroundingReport(claims=(), facts=()),
        materials=MaterialSet(fragments=(SourceFragment(number=1, label='Фрагмент', text='Материал'),)),
    )
    release = Release(
        telegram.destination.id, draft_number, ReleaseStatus.SCHEDULED, datetime(2026, 11, 23, 15, 30, tzinfo=UTC),
        'Europe/Moscow', retry_at=datetime(2026, 11, 23, 15, 31, 40, tzinfo=UTC),
    )
    card = replace(card, draft_number=draft_number, version=version, release=release)
    service.get_card.side_effect = None
    service.get_card.return_value = card

    await notify_release(telegram.bot, card)
    notice = telegram.session.messages[-1]
    assert '2026-11-23 18:31:40' in notice.text and 'Europe/Moscow' in notice.text
    assert notice.chat_id == card.editor_id and card.version.text not in notice.text
    await telegram.click(telegram.button('Открыть карточку'))
    assert telegram.session.messages[-2].text == card.version.text
    assert 'Отчёт о проверке по материалам' in telegram.session.messages[-1].text
    cancel = telegram.button('Отменить публикацию')
    assert len(cancel.encode()) <= 64
    service.cancel.return_value = ReleaseChange(card, True)
    await telegram.click(cancel)
    service.cancel.assert_awaited_once_with(1, draft_number, version.id, release.revision)
