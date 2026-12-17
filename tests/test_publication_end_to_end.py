from datetime import UTC, datetime, timedelta
from functools import partial
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from aiogram import Bot
from aiogram.methods import GetChat, GetChatMember, SendMessage
from aiogram.types import ChatFullInfo, ChatMemberAdministrator, ChatMemberOwner, Message
from sqlalchemy.exc import OperationalError
from test_telegram import RecordingSession, Telegram
from test_personal_channels_telegram import FIRST, SECOND, PersonalTelegram
from test_telegram_publisher import admin_data, channel_data, owner_data

from src.application.drafts import DraftService
from src.application.grounding_models import (
    ClaimFinding, Evidence, FindingStatus, GroundedCandidate, GroundingReport, GroundingRound,
    MaterialSet, SourceFragment,
)
from src.application.models import DraftRequest
from src.application.publication import PublicationWorker, ReviewWorker
from src.application.publication_models import (
    ChannelDestination, DeliveryKind, DeliveryOutcome, DeliveryReceipt, ReleaseStatus, ReviewStatus,
)
from src.bot.telegram import build_router
from src.bot.telegram.publication import notify_release
from src.integrations.telegram.publication import TelegramPublisher
from src.repository.publication import PostgresPublicationRepository


CHANNEL = -1001234567890
EDITOR = 1
WHEN = datetime(2031, 2, 1, 12, 0, tzinfo=UTC)


class ChannelSession(RecordingSession):
    def __init__(self):
        super().__init__()
        self.channel_messages = []

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, SendMessage) and method.chat_id == CHANNEL:
            self.channel_messages.append(method)
            return Message.model_validate({
                "message_id": 41,
                "date": WHEN,
                "chat": {"id": CHANNEL, "type": "channel", "title": "Пилот"},
                "text": method.text,
            })
        return await super().make_request(bot, method, timeout)


def make_report(text):
    return GroundingReport(
        claims=(ClaimFinding(
            claim=text,
            status=FindingStatus.SUPPORTED,
            evidence=(Evidence(source_number=1, quote="откроется в 18:30"),),
            question=None,
        ),),
        facts=(),
    )


async def test_editor_schedules_verified_latest_version_and_worker_sends_it_once(repository):
    drafts, engine = repository
    materials = MaterialSet(fragments=(
        SourceFragment(number=1, label="Анонс", text="Клуб откроется в 18:30."),
    ))
    original = "Открытие клуба в 18:30."
    edited = "Ровно в 18:30 откроется клуб."
    request = DraftRequest("Клуб", "Участники", 10, 100, materials=materials)
    await drafts.submit(uuid4(), EDITOR, request)
    first_check = GroundingRound(
        candidate=GroundedCandidate(text=original, evidence=(), questions=()),
        report=make_report(original),
        validated=True,
    )
    job = await drafts.complete(await drafts.claim_next(), original, grounding=(first_check,))
    releases = PostgresPublicationRepository(engine, CHANNEL)
    initial = await releases.get_card(EDITOR, job.draft_number)

    telegram = Telegram()
    telegram.session = ChannelSession()
    telegram.bot = Bot("42:test-token", session=telegram.session)
    telegram.service = DraftService(drafts)
    telegram.dispatcher = telegram.new_dispatcher(lambda service, editors: build_router(
        service, editors, publication_service=releases, destination=ChannelDestination(CHANNEL, "Пилот"),
    ))
    await telegram.message(f"/release {job.draft_number}", editor_id=EDITOR)
    await telegram.click(telegram.button("Редактировать текст"), editor_id=EDITOR)
    await telegram.message(edited, editor_id=EDITOR)
    changed = await releases.get_card(EDITOR, job.draft_number)
    assert changed.version.number == 2
    assert changed.version.review == ReviewStatus.PENDING

    await telegram.click(telegram.button("Запланировать"), editor_id=EDITOR)
    await telegram.message("2031-02-01 15:00 Europe/Moscow", editor_id=EDITOR)
    confirmation = telegram.button("Подтвердить время")
    await telegram.click(confirmation, editor_id=EDITOR)
    await telegram.click(confirmation, editor_id=EDITOR)
    scheduled = await releases.get_card(EDITOR, job.draft_number)
    assert scheduled.release.scheduled_at == WHEN
    assert scheduled.release.zone == "Europe/Moscow"

    verifier = AsyncMock()
    verifier.verify.return_value = make_report(edited)
    assert await ReviewWorker(releases, verifier).run_once()
    verifier.verify.assert_awaited_once_with(request, edited)

    clock = [WHEN - timedelta(seconds=1)]
    reopened = PostgresPublicationRepository(engine, CHANNEL)
    await reopened.recover_sending()
    delivery = PublicationWorker(
        reopened, TelegramPublisher(telegram.bot, CHANNEL), partial(notify_release, telegram.bot),
        clock=lambda: clock[0],
    )
    assert not await delivery.run_once()
    clock[0] = WHEN
    assert await delivery.run_once()
    assert not await delivery.run_once()
    assert [message.text for message in telegram.session.channel_messages] == [edited]

    published = await reopened.get_card(EDITOR, job.draft_number)
    assert published.release.status == ReleaseStatus.PUBLISHED
    assert published.release.message_id == 41
    assert published.release.sent_version_id == changed.version.id
    assert published.release.sent_version_id != initial.version.id
    assert published.version.report == make_report(edited)


async def test_loss_before_saving_success_cannot_cause_a_second_send(repository, monkeypatch):
    drafts, engine = repository
    await drafts.submit(uuid4(), EDITOR, DraftRequest("Клуб", "Участники", 1, 100))
    job = await drafts.complete(await drafts.claim_next(), "Пост для канала.")
    releases = PostgresPublicationRepository(engine, CHANNEL)
    ready = await releases.get_card(EDITOR, job.draft_number)
    scheduled = await releases.schedule(
        EDITOR, job.draft_number, ready.version.id, 0, WHEN, "UTC", WHEN - timedelta(seconds=1),
    )
    assert scheduled.applied
    publisher = AsyncMock()
    publisher.deliver.return_value = DeliveryOutcome(DeliveryKind.SENT, DeliveryReceipt(CHANNEL, 21, WHEN))
    monkeypatch.setattr(releases, "finish_delivery", AsyncMock(
        side_effect=OperationalError(None, None, OSError("database unavailable")),
    ))

    with pytest.raises(OperationalError):
        await PublicationWorker(releases, publisher, AsyncMock(), clock=lambda: WHEN).run_once()

    reopened = PostgresPublicationRepository(engine, CHANNEL)
    await reopened.recover_sending()
    unknown = await reopened.get_card(EDITOR, job.draft_number)
    assert unknown.release.status == ReleaseStatus.UNKNOWN
    retry = await reopened.retry(EDITOR, job.draft_number, unknown.version.id, unknown.release.revision, WHEN)
    assert not retry.applied
    assert not await PublicationWorker(reopened, publisher, AsyncMock(), clock=lambda: WHEN).run_once()
    assert publisher.deliver.await_count == 1


async def test_two_personal_channels_from_connection_to_delivery(repository):
    drafts, engine = repository
    connections = {FIRST.id: (1, FIRST.title), SECOND.id: (2, SECOND.title)}

    class PersonalChannelSession(RecordingSession):
        def __init__(self):
            super().__init__()
            self.published = []

        async def make_request(self, bot, method, timeout=None):
            if isinstance(method, GetChat):
                _, title = connections[method.chat_id]
                return ChatFullInfo.model_validate(channel_data(id=method.chat_id, title=title))
            if isinstance(method, GetChatMember):
                editor, _ = connections[method.chat_id]
                if method.user_id == bot.id:
                    return ChatMemberAdministrator.model_validate(admin_data())
                assert method.user_id == editor
                return ChatMemberOwner.model_validate(owner_data(editor))
            if isinstance(method, SendMessage) and method.chat_id in connections:
                self.published.append(method)
                return Message.model_validate({
                    "message_id": 41,
                    "date": WHEN,
                    "chat": {"id": method.chat_id, "type": "channel", "title": connections[method.chat_id][1]},
                    "text": method.text,
                })
            return await super().make_request(bot, method, timeout)

    releases = PostgresPublicationRepository(engine, None)
    session = PersonalChannelSession()
    bot = Bot("42:test-token", session=session)
    publisher = TelegramPublisher(bot, None)
    telegram = PersonalTelegram(releases, publisher)
    telegram.session = session
    telegram.bot = bot
    telegram.service = DraftService(drafts)
    telegram.dispatcher = telegram.new_dispatcher(build_router)
    numbers = {}
    for editor, destination in ((1, FIRST), (2, SECOND)):
        await telegram.message("/connectchannel", editor_id=editor)
        await telegram.share(telegram.request().request_id, destination.id, editor_id=editor)
        await telegram.click(telegram.button("Подтвердить подключение"), editor_id=editor)
        assert await releases.get_destination(editor) == destination
        await drafts.submit(uuid4(), editor, DraftRequest("Клуб", "Участники", 1, 100))
        job = await drafts.complete(await drafts.claim_next(), f"Пост редактора {editor}.")
        numbers[editor] = job.draft_number
        await telegram.message(f"/release {job.draft_number}", editor_id=editor)
        await telegram.click(telegram.button("Запланировать"), editor_id=editor)
        await telegram.message("2031-02-01 15:00 Europe/Moscow", editor_id=editor)
        await telegram.click(telegram.button("Подтвердить время"), editor_id=editor)
        scheduled = await releases.get_card(editor, job.draft_number)
        assert scheduled.release.scheduled_at == WHEN
        assert scheduled.release.channel_id == destination.id

    await telegram.message("/channels", editor_id=1)
    await telegram.click(telegram.button("Отключить канал"), editor_id=1)
    await telegram.click(telegram.button("Подтвердить отключение"), editor_id=1)
    worker = PublicationWorker(releases, publisher, partial(notify_release, bot), clock=lambda: WHEN)
    assert await worker.run_once()
    assert not await worker.run_once()
    assert [(message.chat_id, message.text) for message in session.published] == [(SECOND.id, "Пост редактора 2.")]
    first = await releases.get_card(1, numbers[1])
    second = await releases.get_card(2, numbers[2])
    assert first.release.status == ReleaseStatus.CANCELLED
    assert second.release.status == ReleaseStatus.PUBLISHED
