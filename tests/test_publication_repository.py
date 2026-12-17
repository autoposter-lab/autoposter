import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from src.application.grounding_models import (
    GroundedCandidate,
    GroundingReport,
    GroundingRound,
    MaterialSet,
    SourceFragment,
)
from src.application.models import DraftRequest
from src.application.publication_models import (
    ChannelDestination,
    DeliveryAttempt,
    DeliveryKind,
    DeliveryOutcome,
    DeliveryReceipt,
    ReleaseStatus,
    ReviewResult,
    ReviewStatus,
)
from src.repository.publication import PostgresPublicationRepository


EDITOR = 123
CHANNEL = -100123
NOW = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)
DUE = NOW + timedelta(minutes=30)
ZONE = "Europe/Moscow"


async def ready(repository, *, materials=None, editor_id=EDITOR):
    drafts, engine = repository
    submitted = await drafts.submit(uuid4(), editor_id, DraftRequest("Тема", "Читатели", 3, 40, materials=materials))
    job = await drafts.claim_next()
    report = GroundingReport(claims=(), facts=())
    rounds = (
        (
            GroundingRound(
                candidate=GroundedCandidate(text="Пост", evidence=(), questions=()), report=report, validated=True
            ),
        )
        if materials
        else ()
    )
    completed = await drafts.complete(job, "Пост", grounding=rounds)
    service = PostgresPublicationRepository(engine, CHANNEL)
    card = await service.get_card(editor_id, completed.draft_number)
    assert card.version.number == 1 and card.version.text == "Пост"
    assert card.version.report == (report if materials else None)
    assert card.version.review == ReviewStatus.PASSED
    assert submitted.id == completed.id
    return service, card


async def schedule(service, card, when=DUE, now=NOW):
    revision = card.release.revision if card.release else 0
    return await service.schedule(EDITOR, card.draft_number, card.version.id, revision, when, ZONE, now)


async def test_capture_freezes_latest_edit_and_commits_once(repository):
    service, original = await ready(repository)
    number, version = original.draft_number, original.version.id
    assert await service.list_cards(EDITOR + 1) == []
    assert not (await service.edit(EDITOR + 1, number, version, "Чужая правка")).applied
    assert not (await service.edit(EDITOR, number, version, " x ")).applied
    assert not (await schedule(service, original, when=NOW)).applied
    planned = (await schedule(service, original)).card
    assert planned.release.zone == ZONE
    assert not (await schedule(service, original)).applied
    edited = (await service.edit(EDITOR, number, version, " Новый\r\nтекст  ")).card
    assert edited.version.text == "Новый\nтекст"
    assert edited.version.number == 2 and edited.version.id != version
    assert not (await service.cancel(EDITOR, number, version, planned.release.revision)).applied
    assert await service.claim_due(DUE - timedelta(microseconds=1)) is None
    results = await asyncio.gather(*(service.claim_due(DUE) for _ in range(4)))
    (attempt,) = [result for result in results if result is not None]
    assert isinstance(attempt, DeliveryAttempt)
    assert (attempt.version_id, attempt.text, attempt.channel_id) == (edited.version.id, "Новый\nтекст", CHANNEL)
    sending = await service.get_card(EDITOR, number)
    assert not (await service.cancel(EDITOR, number, edited.version.id, sending.release.revision)).applied
    assert not (await schedule(service, sending)).applied
    final_edit = await service.edit(EDITOR, number, edited.version.id, "Правка после захвата")
    assert final_edit.applied
    sent = DeliveryOutcome(DeliveryKind.SENT, receipt=DeliveryReceipt(CHANNEL, 31, DUE))
    published = await service.finish_delivery(attempt, sent, DUE)
    assert published.release.status == ReleaseStatus.PUBLISHED
    assert published.release.sent_version_id == edited.version.id
    assert published.release.message_id == 31 and published.release.sent_at == DUE
    assert published.version == final_edit.card.version
    assert await service.finish_delivery(attempt, sent, DUE) is None
    assert await service.list_cards(EDITOR) == [published]


async def test_move_and_cancel_keep_old_actions_from_capturing(repository):
    service, original = await ready(repository)
    planned = (await schedule(service, original)).card
    moved = (await schedule(service, planned, DUE + timedelta(hours=1))).card
    assert await service.claim_due(DUE) is None
    cancelled = await service.cancel(EDITOR, moved.draft_number, moved.version.id, moved.release.revision)
    assert cancelled.applied and cancelled.card.release.status == ReleaseStatus.CANCELLED
    assert not (await schedule(service, planned)).applied
    assert await service.claim_due(DUE + timedelta(days=1)) is None
    assert (await schedule(service, cancelled.card)).applied


async def test_review_and_failure_belong_to_exact_edited_version(repository):
    materials = MaterialSet(fragments=(SourceFragment(number=1, label="Источник", text="Пост"),))
    service, original = await ready(repository, materials=materials)
    number = original.draft_number
    planned = (await schedule(service, original)).card
    first = (await service.edit(EDITOR, number, planned.version.id, "Первая правка")).card
    assert first.version.review == ReviewStatus.PENDING and first.version.report is None
    old_task = await service.claim_review()
    second = (await service.edit(EDITOR, number, first.version.id, "Вторая правка")).card
    assert old_task.request.materials == materials
    await service.finish_review(old_task, ReviewResult(ReviewStatus.FAILED, reason="Неверная дата"))
    blocked = await service.claim_due(DUE)
    assert blocked.release.status == ReleaseStatus.FAILED and blocked.release.error
    assert blocked.version.id == second.version.id and blocked.version.review == ReviewStatus.PENDING
    assert not (await service.retry(EDITOR, number, second.version.id, blocked.release.revision, DUE)).applied
    latest = await service.claim_review()
    assert latest.version_id == second.version.id
    assert await service.claim_review() is None
    await service.recover_reviews()
    assert await service.claim_review() == latest
    report = GroundingReport(claims=(), facts=())
    await service.finish_review(latest, ReviewResult(ReviewStatus.PASSED, report=report))
    retry = await service.retry(EDITOR, number, second.version.id, blocked.release.revision, DUE)
    assert retry.applied and retry.card.version.report == report
    assert (await service.claim_due(DUE)).text == "Вторая правка"


async def test_rate_limits_keep_original_deadline_and_bound_retries(repository):
    service, original = await ready(repository)
    await schedule(service, original)
    now = DUE
    for count in range(4):
        attempt = await service.claim_due(now)
        result = await service.finish_delivery(
            attempt, DeliveryOutcome(DeliveryKind.RATE_LIMITED, retry_after=30), now
        )
        assert result.release.scheduled_at == DUE
        assert result.release.retry_at == now + timedelta(seconds=30)
        assert result.release.status == (ReleaseStatus.FAILED if count == 3 else ReleaseStatus.SCHEDULED)
        assert await service.claim_due(now + timedelta(seconds=29)) is None
        now += timedelta(seconds=30)
    assert await service.claim_due(now) is None
    retry = await service.retry(
        EDITOR, result.draft_number, result.version.id, result.release.revision, now - timedelta(seconds=15)
    )
    assert retry.applied and await service.claim_due(now - timedelta(seconds=1)) is None
    attempt = await service.claim_due(now)
    failed = await service.finish_delivery(attempt, DeliveryOutcome(DeliveryKind.REJECTED, reason="Нет прав"), now)
    assert failed.release.status == ReleaseStatus.FAILED and failed.release.error == "Нет прав"
    assert await service.claim_due(now) is None


@pytest.mark.parametrize("restart", [True, False])
async def test_unknown_can_only_be_reconciled_with_the_captured_message(repository, restart):
    service, card = await ready(repository)
    await schedule(service, card)
    start = DUE + timedelta(microseconds=500_000)
    attempt = await service.claim_due(start)
    if restart:
        await service.recover_sending()
    else:
        await service.finish_delivery(attempt, DeliveryOutcome(DeliveryKind.UNKNOWN, reason="Нет ответа"), start)
    card = await service.get_card(EDITOR, card.draft_number)
    number, revision = card.draft_number, card.release.revision
    assert card.release.status == ReleaseStatus.UNKNOWN
    assert not (await service.retry(EDITOR, number, card.version.id, revision, start)).applied
    assert not (await service.cancel(EDITOR, number, card.version.id, revision)).applied
    assert not (await schedule(service, card)).applied
    assert await service.claim_due(start + timedelta(days=10)) is None
    assert await service.finish_delivery(attempt, DeliveryOutcome(DeliveryKind.REJECTED), start) is None
    await service.edit(EDITOR, number, card.version.id, "Новый текст")
    receipt = DeliveryReceipt(CHANNEL, 11, DUE)
    for bad in (
        DeliveryReceipt(CHANNEL + 1, 11, DUE),
        DeliveryReceipt(CHANNEL, 0, DUE),
        DeliveryReceipt(CHANNEL, 11, DUE - timedelta(seconds=1)),
    ):
        assert not (await service.reconcile(EDITOR, number, revision, bad, "Пост")).applied
    assert not (await service.reconcile(EDITOR, number, revision, receipt, "Новый текст")).applied
    outcome = await service.reconcile(EDITOR, number, revision, receipt, "Пост")
    assert outcome.applied and outcome.card.release.sent_version_id == attempt.version_id
    assert outcome.card.release.message_id == 11 and outcome.card.release.sent_at == DUE

    _, other = await ready(repository)
    await schedule(service, other)
    await service.claim_due(start)
    await service.recover_sending()
    other = await service.get_card(EDITOR, other.draft_number)
    duplicate = await service.reconcile(EDITOR, other.draft_number, other.release.revision, receipt, "Пост")
    assert not duplicate.applied and duplicate.card.release.status == ReleaseStatus.UNKNOWN


@pytest.mark.parametrize("change", ["edit", "schedule"])
async def test_downgrade_protects_edits_and_release_history(repository, change):
    service, card = await ready(repository)
    if change == "edit":
        await service.edit(EDITOR, card.draft_number, card.version.id, "Правка")
    else:
        await schedule(service, card)
    _, engine = repository
    config = Config(Path(__file__).resolve().parents[1] / "alembic.ini")

    def downgrade(connection):
        config.attributes["connection"] = connection
        command.downgrade(config, "0003_blog_series")

    with pytest.raises(DBAPIError, match="Cannot downgrade"):
        async with engine.begin() as connection:
            await connection.run_sync(downgrade)
    async with engine.connect() as connection:
        assert (
            await connection.scalar(text("SELECT version_num FROM alembic_version")) == "0005_channel_connections"
        )


async def test_reconciliation_preserves_when_the_uncertain_call_ended(repository):
    service, card = await ready(repository)
    await schedule(service, card)
    attempt = await service.claim_due(DUE)
    finished = DUE + timedelta(seconds=15)
    unknown = await service.finish_delivery(
        attempt, DeliveryOutcome(DeliveryKind.UNKNOWN, reason="Тайм-аут"), finished
    )
    receipt = DeliveryReceipt(CHANNEL, 42, DUE + timedelta(seconds=1))
    result = await service.reconcile(EDITOR, card.draft_number, unknown.release.revision, receipt, "Пост")
    assert result.applied
    async with repository[1].connect() as conn:
        saved = (await conn.execute(text("SELECT started_at, finished_at, reason FROM delivery_attempts"))).one()
    assert saved == (DUE, finished, "Тайм-аут")


async def test_confirmed_send_uses_time_from_telegram_even_if_the_local_clock_is_ahead(repository):
    service, card = await ready(repository)
    await schedule(service, card)
    attempt = await service.claim_due(DUE)
    receipt = DeliveryReceipt(CHANNEL, 23, DUE - timedelta(seconds=2))
    result = await service.finish_delivery(attempt, DeliveryOutcome(DeliveryKind.SENT, receipt), DUE)
    assert result.release.status == ReleaseStatus.PUBLISHED and result.release.sent_at == receipt.sent_at


async def test_preexisting_series_pins_generation_version_and_uses_its_materials_override(repository):
    from src.application.series_models import SeriesPlan, SeriesPostPlan, SeriesProfile

    drafts, engine = repository
    config = Config(Path(__file__).resolve().parents[1] / "alembic.ini")

    def migrate(conn, direction, revision):
        config.attributes["connection"] = conn
        direction(config, revision)

    async with engine.begin() as conn:
        await conn.run_sync(migrate, command.downgrade, "0003_blog_series")

    original = MaterialSet(fragments=(SourceFragment(number=1, label="Справка", text="Старые сведения"),))
    corrected = MaterialSet(fragments=(SourceFragment(number=1, label="Справка", text="Готовый текст"),))
    series_id = uuid4()
    plan = SeriesPlan(
        profile=SeriesProfile(theme="Сад", audience="Читатели", rules="Примеры"),
        min_chars=3,
        max_chars=40,
        posts=tuple(
            SeriesPostPlan(
                number=i,
                topic=f"Тема {(i + 1) // 2}",
                angle="Уход" if i % 2 else "Выбор",
                contribution=f"Пример {i}",
                materials=original,
            )
            for i in range(1, 11)
        ),
    )
    await drafts.submit_series(series_id, EDITOR, plan)
    await drafts.fail(await drafts.claim_next(), "Нужны свежие сведения.")
    await drafts.update_series_materials(EDITOR, series_id, 1, 1, corrected)
    report = GroundingReport(claims=(), facts=())
    checked = GroundingRound(
        candidate=GroundedCandidate(text="Готовый текст", evidence=(), questions=()), validated=True, report=report
    )
    job = await drafts.complete(await drafts.claim_next(), "Готовый текст", grounding=(checked,))
    async with engine.begin() as conn:
        old_id = await conn.scalar(text("SELECT accepted_version_id FROM series_posts WHERE number = 1"))
        await conn.run_sync(migrate, command.upgrade, "head")

    service = PostgresPublicationRepository(engine, CHANNEL)
    card = await service.get_card(EDITOR, job.draft_number)
    assert (card.version.id, card.version.materials, card.version.report) == (old_id, corrected, report)
    edited = (await service.edit(EDITOR, job.draft_number, old_id, "Свежая правка")).card
    task = await service.claim_review()
    assert task.request.materials == corrected and task.version_id == edited.version.id
    next_job = await drafts.claim_next()
    (previous,) = next_job.series_context.history
    assert (previous.version_id, previous.text) == (old_id, "Готовый текст")


@pytest.mark.parametrize("action", ["cancel", "retime"])
async def test_editor_action_and_capture_have_one_winner(repository, action):
    service, original = await ready(repository)
    card = (await schedule(service, original)).card
    if action == "cancel":
        change = service.cancel(EDITOR, card.draft_number, card.version.id, card.release.revision)
    else:
        change = schedule(service, card, when=DUE + timedelta(hours=1))
    capture, changed = await asyncio.gather(service.claim_due(DUE), change)
    if changed.applied:
        assert capture is None
        assert await service.claim_due(DUE) is None
    else:
        assert isinstance(capture, DeliveryAttempt)
        assert changed.card.release.status == ReleaseStatus.SENDING


async def test_capture_skips_draft_while_editor_holds_the_lock(repository):
    service, first = await ready(repository)
    _, second = await ready(repository)
    await schedule(service, first)
    await schedule(service, second)
    async with repository[1].begin() as conn:
        await conn.execute(
            text("SELECT number FROM drafts WHERE number = :n FOR UPDATE"), {"n": first.draft_number}
        )
        async with asyncio.timeout(3):
            claimed = await service.claim_due(DUE)
        assert claimed.draft_number == second.draft_number
    assert (await service.claim_due(DUE)).draft_number == first.draft_number


async def test_failed_capture_rolls_back_attempt_and_preserves_schedule(repository):
    from sqlalchemy.exc import IntegrityError

    service, card = await ready(repository)
    planned = (await schedule(service, card)).card
    async with repository[1].begin() as conn:
        await conn.execute(text("ALTER TABLE releases ADD CHECK (status <> 'sending')"))
    with pytest.raises(IntegrityError):
        await service.claim_due(DUE)
    assert await service.get_card(EDITOR, card.draft_number) == planned
    async with repository[1].connect() as conn:
        assert await conn.scalar(text("SELECT COUNT(*) FROM delivery_attempts")) == 0


async def personal_schedule(service, card, channel_id, *, when=DUE):
    return await service.schedule(
        card.editor_id, card.draft_number, card.version.id,
        card.release.revision if card.release else 0, when, ZONE, NOW, channel_id=channel_id,
    )


async def test_personal_channels_isolate_owners_and_route_deliveries(repository):
    _, first = await ready(repository)
    other_editor = EDITOR + 1
    _, second = await ready(repository, editor_id=other_editor)
    service = PostgresPublicationRepository(repository[1], None)
    first_destination = ChannelDestination(CHANNEL, "Первый канал")
    second_destination = ChannelDestination(CHANNEL - 1, "Второй канал")
    assert await service.get_destination(EDITOR) is None
    assert not (await personal_schedule(service, first, CHANNEL)).applied
    assert await service.connect_destination(EDITOR, first_destination)
    assert not await service.connect_destination(other_editor, first_destination)
    assert await service.connect_destination(other_editor, second_destination)
    assert await service.get_destination(EDITOR) == first_destination
    assert await service.get_destination(other_editor) == second_destination
    assert await service.get_card(other_editor, first.draft_number) is None
    assert not (await personal_schedule(service, first, second_destination.id)).applied
    assert (await personal_schedule(service, first, first_destination.id)).applied
    assert (await personal_schedule(service, second, second_destination.id)).applied
    assert (await service.list_cards(EDITOR))[0].draft_number == first.draft_number
    assert not await service.disconnect_destination(other_editor, first_destination.id)
    for editor_id, destination in ((EDITOR, first_destination), (other_editor, second_destination)):
        attempt = await service.claim_due(DUE)
        assert isinstance(attempt, DeliveryAttempt)
        assert (attempt.editor_id, attempt.channel_id) == (editor_id, destination.id)
        result = await service.finish_delivery(
            attempt, DeliveryOutcome(DeliveryKind.SENT, DeliveryReceipt(destination.id, 12, DUE)), DUE,
        )
        assert result.release.status == ReleaseStatus.PUBLISHED
    assert await service.claim_due(DUE) is None


@pytest.mark.parametrize("reconnect", [False, True])
async def test_connection_change_cancels_old_jobs_without_retargeting(repository, reconnect):
    _, first = await ready(repository)
    _, second = await ready(repository, editor_id=EDITOR + 1)
    service = PostgresPublicationRepository(repository[1], None)
    destination = ChannelDestination(CHANNEL, "Первый канал")
    other_destination = ChannelDestination(CHANNEL - 1, "Второй канал")
    assert await service.connect_destination(EDITOR, destination)
    assert await service.connect_destination(EDITOR + 1, other_destination)
    planned = (await personal_schedule(service, first, CHANNEL)).card
    assert (await personal_schedule(service, second, other_destination.id)).applied
    if reconnect:
        assert await service.disconnect_destination(EDITOR, CHANNEL)
        assert await service.connect_destination(EDITOR, destination)
    else:
        assert await service.connect_destination(EDITOR, ChannelDestination(CHANNEL - 2, "Новый канал"))
    old = await service.get_card(EDITOR, first.draft_number)
    assert old.release.channel_id == CHANNEL
    assert old.release.status == ReleaseStatus.CANCELLED
    assert old.release.revision > planned.release.revision and old.release.error
    current = await service.get_destination(EDITOR)
    assert not (await personal_schedule(service, old, current.id)).applied
    assert not (await personal_schedule(service, planned, current.id)).applied
    attempt = await service.claim_due(DUE)
    assert attempt.editor_id == EDITOR + 1 and attempt.channel_id == other_destination.id
    assert await service.claim_due(DUE) is None


async def test_disconnect_waits_for_delivery_outcome_and_reconcile_uses_old_channel(repository):
    _, first = await ready(repository)
    service = PostgresPublicationRepository(repository[1], None)
    assert await service.connect_destination(EDITOR, ChannelDestination(CHANNEL, "Первый канал"))
    await personal_schedule(service, first, CHANNEL)
    attempt = await service.claim_due(DUE)
    assert not await service.disconnect_destination(EDITOR, CHANNEL)
    assert not await service.connect_destination(EDITOR, ChannelDestination(CHANNEL - 1, "Другой"))
    unknown = await service.finish_delivery(attempt, DeliveryOutcome(DeliveryKind.UNKNOWN), DUE)
    assert await service.disconnect_destination(EDITOR, CHANNEL)
    assert await service.connect_destination(EDITOR, ChannelDestination(CHANNEL - 1, "Другой"))
    assert not (await service.reconcile(
        EDITOR, first.draft_number, unknown.release.revision, DeliveryReceipt(CHANNEL - 1, 4, DUE), "Пост",
    )).applied
    outcome = await service.reconcile(
        EDITOR, first.draft_number, unknown.release.revision, DeliveryReceipt(CHANNEL, 4, DUE), "Пост",
    )
    assert outcome.applied and outcome.card.release.status == ReleaseStatus.PUBLISHED


async def test_personal_release_requires_current_version_and_channel_on_retry(repository):
    _, first = await ready(repository)
    service = PostgresPublicationRepository(repository[1], None)
    assert await service.connect_destination(EDITOR, ChannelDestination(CHANNEL, "Канал"))
    assert (await personal_schedule(service, first, CHANNEL)).applied
    edited = await service.edit(EDITOR, first.draft_number, first.version.id, "Новый текст")
    failure = await service.claim_due(DUE)
    assert failure.release.status == ReleaseStatus.FAILED
    assert failure.version == edited.card.version and failure.release.error
    args = (EDITOR, first.draft_number, failure.version.id, failure.release.revision, DUE)
    assert not (await service.retry(*args)).applied
    assert not (await service.retry(*args, channel_id=CHANNEL - 1)).applied
    assert (await service.retry(*args, channel_id=CHANNEL)).applied
    attempt = await service.claim_due(DUE)
    assert attempt.version_id == failure.version.id and attempt.text == "Новый текст"


async def test_fixed_and_personal_releases_do_not_share_queues(repository):
    fixed, first = await ready(repository)
    _, second = await ready(repository)
    personal = PostgresPublicationRepository(repository[1], None)
    assert await personal.connect_destination(EDITOR, ChannelDestination(CHANNEL, "Канал"))
    assert (await schedule(fixed, first)).applied
    assert not (await personal_schedule(personal, first, CHANNEL)).applied
    assert (await personal_schedule(personal, second, CHANNEL)).applied
    assert not (await schedule(fixed, second)).applied
    legacy_attempt = await fixed.claim_due(DUE)
    assert legacy_attempt.draft_number == first.draft_number
    assert await fixed.claim_due(DUE) is None
    personal_attempt = await personal.claim_due(DUE)
    assert personal_attempt.draft_number == second.draft_number
    assert await personal.claim_due(DUE) is None


async def test_two_editors_cannot_connect_the_same_channel_concurrently(repository):
    service = PostgresPublicationRepository(repository[1], None)
    destination = ChannelDestination(CHANNEL, "Канал")
    editors = (EDITOR, EDITOR + 1)
    results = await asyncio.gather(*(service.connect_destination(editor, destination) for editor in editors))
    assert sum(results) == 1
    for editor, connected in zip(editors, results, strict=True):
        assert await service.get_destination(editor) == (destination if connected else None)


async def test_personal_disconnect_and_claim_have_one_winner(repository):
    _, card = await ready(repository)
    service = PostgresPublicationRepository(repository[1], None)
    assert await service.connect_destination(EDITOR, ChannelDestination(CHANNEL, "Канал"))
    assert (await personal_schedule(service, card, CHANNEL)).applied
    attempt, disconnected = await asyncio.gather(
        service.claim_due(DUE), service.disconnect_destination(EDITOR, CHANNEL),
    )
    saved = await service.get_card(EDITOR, card.draft_number)
    if disconnected:
        assert attempt is None
        assert saved.release.status == ReleaseStatus.CANCELLED
        assert await service.get_destination(EDITOR) is None
    else:
        assert isinstance(attempt, DeliveryAttempt)
        assert saved.release.status == ReleaseStatus.SENDING
        assert await service.get_destination(EDITOR) is not None
