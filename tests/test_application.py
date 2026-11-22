import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from src.application.drafts import DraftWorker
from src.application.models import DraftJob, DraftRequest, GenerationError, GenerationResult, JobStatus


def make_job(min_chars: int = 3, max_chars: int = 12) -> DraftJob:
    return DraftJob(
        id=uuid4(),
        editor_id=123,
        request=DraftRequest("Тема", "Читатели", min_chars, max_chars),
        attempt=1,
        status=JobStatus.RUNNING,
    )


def make_worker(job: DraftJob, model_replies: list[str | GenerationError]):
    repository = AsyncMock()
    repository.claim_next.return_value = job
    repository.complete.side_effect = lambda claimed, text: replace(
        claimed, status=JobStatus.READY, draft_number=1, text=text
    )
    repository.fail.side_effect = lambda claimed, reason: replace(
        claimed, status=JobStatus.FAILED, error=reason
    )

    generator = AsyncMock()
    generator.generate.side_effect = [
        GenerationResult(reply, "test-model", 20, 10) if isinstance(reply, str) else reply
        for reply in model_replies
    ]
    notify = AsyncMock()

    worker = DraftWorker(repository, generator, notify, prompt_version="test", model_name="test-model")
    return worker, repository, generator, notify


@pytest.mark.parametrize(("topic", "audience", "minimum", "maximum"), [
    ("  ", "читатели", 1, 10),
    ("тема", "", 1, 10),
    ("тема\x00", "читатели", 1, 10),
    ("тема", "читатели", 0, 10),
    ("тема", "читатели", 3, 2),
    ("тема", "читатели", 1, 4097),
])
def test_request_rejects_empty_fields_and_invalid_range(topic, audience, minimum, maximum):
    with pytest.raises(ValueError):
        DraftRequest(topic, audience, minimum, maximum)


async def test_worker_normalizes_text_and_persists_it_before_notification():
    job = make_job()
    worker, repository, generator, notify = make_worker(job, ["  Привет\r\nмир  "])

    async def verify_committed(result):
        repository.complete.assert_awaited_once_with(job, "Привет\nмир")
        assert result.text == "Привет\nмир"

    notify.side_effect = verify_committed

    assert await worker.run_once()
    notify.assert_awaited_once()
    generator.generate.assert_awaited_once_with(job.request)


async def test_worker_repairs_length_at_most_once():
    job = make_job()
    worker, repository, generator, notify = make_worker(job, ["Ж", "Д" * 13])

    assert await worker.run_once()
    assert generator.generate.await_count == 2
    generator.generate.assert_awaited_with(job.request, previous_text="Ж")
    repository.complete.assert_not_awaited()
    repository.fail.assert_awaited_once()
    assert notify.await_args.args[0].status == JobStatus.FAILED


@pytest.mark.parametrize("reply", [" ", "Текст\x00", GenerationError("Время ожидания модели истекло.")])
async def test_worker_fails_without_repair_if_model_result_is_unusable(reply):
    worker, repository, generator, notify = make_worker(make_job(), [reply])

    assert await worker.run_once()
    generator.generate.assert_awaited_once()
    repository.fail.assert_awaited_once()
    assert notify.await_args.args[0].status == JobStatus.FAILED


async def test_worker_checks_telegram_limit_and_accepts_unicode_boundary():
    job = make_job(4096, 4096)
    expected = "Я🙂" * 2048
    worker, repository, generator, _ = make_worker(job, [expected + "🙂", expected])

    assert await worker.run_once()
    assert generator.generate.await_count == 2
    repository.complete.assert_awaited_once_with(job, expected)


async def test_notification_failure_does_not_change_saved_result():
    job = make_job()
    worker, repository, _, notify = make_worker(job, ["Текст"])
    notify.side_effect = OSError("test delivery failed")

    assert await worker.run_once()
    repository.complete.assert_awaited_once_with(job, "Текст")
    repository.fail.assert_not_awaited()


async def test_worker_skips_notification_for_stale_result():
    worker, repository, _, notify = make_worker(make_job(), ["Текст"])
    repository.complete.side_effect = None
    repository.complete.return_value = None

    assert await worker.run_once()
    notify.assert_not_awaited()


async def test_worker_keeps_claimed_job_for_recovery_after_cancellation():
    job = make_job()
    worker, repository, generator, notify = make_worker(job, [])
    generator.generate.side_effect = asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await worker.run_once()

    repository.complete.assert_not_awaited()
    repository.fail.assert_not_awaited()
    notify.assert_not_awaited()
