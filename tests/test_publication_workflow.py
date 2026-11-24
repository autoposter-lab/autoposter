from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from src.application.grounding_models import (
    ClaimFinding, Evidence, FindingStatus, GroundingReport, MaterialSet, SourceFragment,
)
from src.application.models import DraftRequest
from src.application.publication import PublicationWorker, ReviewWorker, parse_local_time
from src.application.publication_models import (
    DeliveryAttempt, DeliveryKind, DeliveryOutcome, DeliveryReceipt,
    DraftVersion, ReleaseCard, ReviewStatus, ReviewTask,
)


NOW = datetime(2030, 1, 1, tzinfo=UTC)
ATTEMPT = DeliveryAttempt(id=13, editor_id=123, draft_number=1, version_id=2, text="Пост.", channel_id=-100123)
CARD = ReleaseCard(1, 123, "Тема", DraftVersion(2, 1, "Пост.", ReviewStatus.PASSED))


def test_local_time_converts_original_zone_to_utc():
    instant, zone = parse_local_time("2026-11-23 18:30 Europe/Moscow")
    assert instant == datetime(2026, 11, 23, 15, 30, tzinfo=UTC)
    assert zone == "Europe/Moscow"


def test_repeated_hour_requires_matching_offset():
    with pytest.raises(ValueError, match="смещение"):
        parse_local_time("2026-10-25 02:30 Europe/Berlin")
    with pytest.raises(ValueError, match="смещение"):
        parse_local_time("2026-10-25 02:30 Europe/Berlin +03:00")

    first, _ = parse_local_time("2026-10-25 02:30 Europe/Berlin +02:00")
    second, _ = parse_local_time("2026-10-25 02:30 Europe/Berlin +01:00")
    assert first == datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
    assert second == datetime(2026, 10, 25, 1, 30, tzinfo=UTC)


@pytest.mark.parametrize("value", [
    "2026-03-29 02:30 Europe/Berlin",
    "2026-11-23 18:30 Europe/Fiction",
    "2026-12-32 19:00 Europe/Moscow",
    "завтра",
])
def test_local_time_rejects_bad_or_nonexistent_input(value):
    with pytest.raises(ValueError):
        parse_local_time(value)


async def test_publication_notifies_only_after_saving_receipt():
    repo = AsyncMock()
    repo.claim_due.return_value = ATTEMPT
    repo.finish_delivery.return_value = CARD
    sender = AsyncMock()
    outcome = DeliveryOutcome(DeliveryKind.SENT, DeliveryReceipt(-100123, 51, NOW))
    sender.deliver.return_value = outcome

    async def verify_committed(card):
        assert card == CARD
        repo.finish_delivery.assert_awaited_once_with(ATTEMPT, outcome, NOW)

    worker = PublicationWorker(repo, sender, verify_committed, clock=lambda: NOW)
    assert await worker.run_once()
    sender.deliver.assert_awaited_once_with(ATTEMPT)


async def test_failed_review_at_scheduled_time_cannot_call_telegram():
    repo, sender, notify = AsyncMock(), AsyncMock(), AsyncMock()
    repo.claim_due.return_value = CARD
    worker = PublicationWorker(repo, sender, notify, clock=lambda: NOW)

    assert await worker.run_once()
    sender.deliver.assert_not_awaited()
    repo.finish_delivery.assert_not_awaited()
    notify.assert_awaited_once_with(CARD)


async def test_unexpected_delivery_exception_remains_unknown():
    repo, sender, notify = AsyncMock(), AsyncMock(), AsyncMock()
    repo.claim_due.return_value = ATTEMPT
    repo.finish_delivery.return_value = CARD
    sender.deliver.side_effect = RuntimeError("private text")
    worker = PublicationWorker(repo, sender, notify, clock=lambda: NOW)

    assert await worker.run_once()
    assert sender.deliver.await_count == 1
    outcome = repo.finish_delivery.await_args.args[1]
    assert outcome.kind == DeliveryKind.UNKNOWN
    assert "private" not in outcome.reason


@pytest.mark.parametrize("status,expected", [
    (FindingStatus.SUPPORTED, ReviewStatus.PASSED),
    (FindingStatus.UNSUPPORTED, ReviewStatus.FAILED),
])
async def test_edit_review_uses_exact_edited_version_and_saved_sources(status, expected):
    text = "Встреча начинается в 18:30."
    sources = MaterialSet(fragments=(SourceFragment(number=1, label="Анонс", text=text),))
    draft = DraftRequest("Встреча", "Участники", 10, 100, materials=sources)
    task = ReviewTask(version_id=31, request=draft, text=text)
    report = GroundingReport(
        claims=(ClaimFinding(claim=text, status=status, evidence=(Evidence(source_number=1, quote=text),), question=None),),
        facts=(),
    )
    repo, verifier = AsyncMock(), AsyncMock()
    repo.claim_review.return_value = task
    verifier.verify.return_value = report
    worker = ReviewWorker(repo, verifier)

    assert await worker.run_once()
    verifier.verify.assert_awaited_once_with(draft, text)
    stored_task, result = repo.finish_review.await_args.args
    assert stored_task == task
    assert result.status == expected
    assert result.report == report
