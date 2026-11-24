import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from src.application.models import DraftRequest, JobStatus, RequestConflict


pytestmark = pytest.mark.asyncio
REQUEST = DraftRequest("Городские сады", "Садоводы", 1, 200)
EDITOR = 1001


async def test_duplicate_submit_returns_the_current_attempt(repository):
    drafts, _ = repository
    request_id = uuid4()

    first, duplicate = await asyncio.gather(
        drafts.submit(request_id, EDITOR, REQUEST), drafts.submit(request_id, EDITOR, REQUEST)
    )
    assert first == duplicate
    assert first.status == JobStatus.QUEUED
    assert first.attempt == 1

    running = await drafts.claim_next()
    assert running is not None
    failed = await drafts.fail(running, "Причина сбоя")
    assert failed is not None
    assert failed.status == JobStatus.FAILED
    assert failed.error == "Причина сбоя"
    retried = await drafts.retry(EDITOR, request_id)
    assert retried is not None
    assert retried.attempt == 2
    assert await drafts.submit(request_id, EDITOR, REQUEST) == retried


@pytest.mark.parametrize(
    ("editor_id", "different_request"),
    [(EDITOR + 1, REQUEST), (EDITOR, DraftRequest("Другая тема", "Садоводы", 1, 200))],
)
async def test_reused_request_id_with_other_input_or_owner_is_rejected(repository, editor_id, different_request):
    drafts, _ = repository
    request_id = uuid4()
    await drafts.submit(request_id, EDITOR, REQUEST)

    with pytest.raises(RequestConflict):
        await drafts.submit(request_id, editor_id, different_request)


async def test_only_editor_can_read_or_retry_their_request(repository):
    drafts, _ = repository
    request_id = uuid4()
    await drafts.submit(request_id, EDITOR, REQUEST)
    await drafts.submit(uuid4(), EDITOR + 1, REQUEST)
    running = await drafts.claim_next()
    assert running is not None
    await drafts.fail(running, "Причина сбоя")

    assert await drafts.get(EDITOR + 1, request_id) is None
    assert await drafts.retry(EDITOR + 1, request_id) is None
    assert [job.id for job in await drafts.list_recent(EDITOR)] == [request_id]
    other_jobs = await drafts.list_recent(EDITOR + 1)
    assert len(other_jobs) == 1
    assert other_jobs[0].editor_id == EDITOR + 1


async def test_concurrent_claims_take_the_queued_attempt_once(repository):
    drafts, _ = repository
    queued = await drafts.submit(uuid4(), EDITOR, REQUEST)

    claims = await asyncio.gather(*(drafts.claim_next() for _ in range(5)))

    claimed = [job for job in claims if job is not None]
    assert len(claimed) == 1
    assert claimed[0].id == queued.id
    assert claimed[0].status == JobStatus.RUNNING
    assert await drafts.get(EDITOR, queued.id) == claimed[0]


async def test_interruption_preserves_queued_jobs_and_retry_creates_one_attempt(repository):
    drafts, engine = repository
    interrupted_id = uuid4()
    await drafts.submit(interrupted_id, EDITOR, REQUEST)
    interrupted = await drafts.claim_next()
    assert interrupted is not None
    queued_id = uuid4()
    queued = await drafts.submit(queued_id, EDITOR, REQUEST)

    await drafts.interrupt_running()

    saved = await drafts.get(EDITOR, interrupted_id)
    assert saved is not None
    assert saved.status == JobStatus.INTERRUPTED
    assert await drafts.get(EDITOR, queued_id) == queued
    assert await drafts.retry(EDITOR, queued_id) == queued

    retries = await asyncio.gather(*(drafts.retry(EDITOR, interrupted_id) for _ in range(5)))
    assert all(job is not None and job.attempt == 2 and job.status == JobStatus.QUEUED for job in retries)
    async with engine.connect() as connection:
        attempts = await connection.execute(
            text("SELECT attempt, status FROM draft_attempts WHERE request_id = :id ORDER BY attempt"),
            {"id": interrupted_id},
        )
        assert attempts.all() == [(1, "interrupted"), (2, "queued")]


async def test_late_completion_and_failure_cannot_change_retried_request(repository):
    drafts, _ = repository
    request_id = uuid4()
    await drafts.submit(request_id, EDITOR, REQUEST)
    first = await drafts.claim_next()
    assert first is not None
    await drafts.interrupt_running()
    await drafts.retry(EDITOR, request_id)
    second = await drafts.claim_next()
    assert second is not None
    assert second.attempt == 2

    assert await drafts.complete(first, "Запоздалый результат") is None
    assert await drafts.fail(first, "Запоздалая ошибка") is None
    assert await drafts.get(EDITOR, request_id) == second
    ready = await drafts.complete(second, "Актуальный результат")
    assert ready is not None
    assert ready.text == "Актуальный результат"
    assert await drafts.retry(EDITOR, request_id) == ready


async def test_draft_numbers_increase_and_first_versions_identify_the_attempt(repository):
    drafts, engine = repository
    first = await drafts.submit(uuid4(), EDITOR, REQUEST)
    first_attempt = await drafts.claim_next()
    assert first_attempt is not None
    await drafts.fail(first_attempt, "Причина сбоя")
    await drafts.retry(EDITOR, first.id)
    second_attempt = await drafts.claim_next()
    assert second_attempt is not None
    first_draft = await drafts.complete(second_attempt, "Первый текст")
    assert first_draft is not None
    assert first_draft.draft_number is not None

    second = await drafts.submit(uuid4(), EDITOR, REQUEST)
    running = await drafts.claim_next()
    assert running is not None
    second_draft = await drafts.complete(running, "Второй текст")
    assert second_draft is not None
    assert second_draft.draft_number is not None
    assert second_draft.draft_number > first_draft.draft_number
    assert await drafts.complete(second_attempt, "Подмена текста") is None
    assert await drafts.get(EDITOR, first.id) == first_draft
    assert await drafts.get(EDITOR, second.id) == second_draft

    async with engine.connect() as connection:
        versions = await connection.execute(
            text("SELECT id, request_id, version, attempt, source, body FROM draft_versions ORDER BY id")
        )
        first_version, second_version = versions.all()
        assert first_version.id != second_version.id
        assert first_version[1:] == (first.id, 1, 2, "model", "Первый текст")
        assert second_version[1:] == (second.id, 1, 1, "model", "Второй текст")


async def test_version_insert_failure_rolls_back_draft_and_attempt_status(repository):
    drafts, engine = repository
    queued = await drafts.submit(uuid4(), EDITOR, REQUEST)
    running = await drafts.claim_next()
    assert running is not None
    async with engine.begin() as connection:
        await connection.execute(
            text("ALTER TABLE draft_versions ADD CHECK (body <> 'Версия не сохранится')")
        )

    with pytest.raises(IntegrityError):
        await drafts.complete(running, "Версия не сохранится")

    assert await drafts.get(EDITOR, queued.id) == running
    async with engine.connect() as connection:
        assert await connection.scalar(text("SELECT count(*) FROM drafts")) == 0
        assert await connection.scalar(text("SELECT count(*) FROM draft_versions")) == 0

    ready = await drafts.complete(running, "Версия сохранится")
    assert ready is not None
    assert ready.status == JobStatus.READY
    assert ready.text == "Версия сохранится"
