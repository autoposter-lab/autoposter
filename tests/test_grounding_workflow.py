from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from src.application.drafts import DraftWorker
from src.application.grounding_models import (
    ClaimFinding,
    Evidence,
    FactFinding,
    FindingStatus,
    GroundedCandidate,
    GroundingReport,
    MaterialSet,
    RequiredFact,
    SourceFragment,
)
from src.application.models import DraftJob, DraftRequest, GenerationError, JobStatus


FRAGMENTS = (
    SourceFragment(number=1, label="Анонс", text="Запуск проекта назначен на 10 мая.", origin="Пресс-релиз"),
    SourceFragment(number=2, label="Расписание", text="Пилот продлится две недели."),
)
FACT = RequiredFact(number=1, text="Дата запуска", source_number=1)
CITATION = Evidence(source_number=1, quote="назначен на 10 мая")
CANDIDATE = GroundedCandidate(
    text="  Проект запустят 10 мая.\r\nПилот продлится две недели.  ",
    evidence=(CITATION,),
    questions=(),
)


def verified(fact_evidence=(CITATION,), claim_evidence=(CITATION,)):
    return GroundingReport(
        claims=(
            ClaimFinding(
                claim="Проект запустят 10 мая",
                status=FindingStatus.SUPPORTED,
                evidence=claim_evidence,
                question=None,
            ),
            ClaimFinding(
                claim="Пилот продлится две недели.",
                status=FindingStatus.SUPPORTED,
                evidence=(Evidence(source_number=2, quote="Пилот продлится две недели."),),
                question=None,
            ),
        ),
        facts=(FactFinding(
            number=1, status=FindingStatus.SUPPORTED, evidence=fact_evidence, question=None,
        ),),
    )


def setup_worker(reports, candidates=(CANDIDATE,), fragments=FRAGMENTS):
    materials = MaterialSet(fragments=fragments, facts=(FACT,))
    job = DraftJob(
        id=uuid4(), editor_id=123,
        request=DraftRequest("Пилот", "Участники", 20, 200, materials=materials),
        attempt=1, status=JobStatus.RUNNING,
    )
    repository = AsyncMock()
    repository.claim_next.return_value = job
    repository.complete.side_effect = lambda claimed, text, grounding: replace(
        claimed, status=JobStatus.READY, text=text, grounding=grounding,
    )
    repository.fail.side_effect = lambda claimed, reason, grounding: replace(
        claimed, status=JobStatus.FAILED, error=reason, grounding=grounding,
    )
    model = AsyncMock()
    model.write.side_effect = candidates
    model.verify.side_effect = reports
    notify = AsyncMock()
    worker = DraftWorker(
        repository, AsyncMock(), notify, prompt_version="test", model_name="test", grounding=model,
    )
    return worker, job, repository, model, notify


async def test_grounded_draft_is_verified_and_saved_before_notification():
    worker, job, repository, model, notify = setup_worker([verified()])
    text = "Проект запустят 10 мая.\nПилот продлится две недели."

    async def verify_saved(result):
        repository.complete.assert_awaited_once()
        saved_job, saved_text = repository.complete.await_args.args
        assert saved_job == job
        assert saved_text == text
        assert result.grounding[0].validated
        assert result.grounding[0].report == verified()

    notify.side_effect = verify_saved

    assert await worker.run_once()
    model.write.assert_awaited_once()
    model.verify.assert_awaited_once_with(job.request, text)
    repository.fail.assert_not_awaited()
    notify.assert_awaited_once()


@pytest.mark.parametrize("required_status", [FindingStatus.MISSING, FindingStatus.CONFLICTING])
async def test_missing_and_conflicting_facts_stop_generation_and_keep_diagnostics(required_status):
    conflict = SourceFragment(number=2, label="Расписание", text="Запуск проекта назначен на 11 мая.")
    passages = (
        CITATION, Evidence(source_number=2, quote="назначен на 11 мая"),
    ) if required_status == FindingStatus.CONFLICTING else ()
    missing_text = SourceFragment(number=1, label="Анонс", text="Проект планируют запустить.")
    report = GroundingReport(claims=(), facts=(FactFinding(
        number=1, status=required_status, evidence=passages, question="Какую дату запуска указать?",
    ),))
    candidate = GroundedCandidate(text="", evidence=(), questions=("Какую дату запуска указать?",))
    fragments = (FRAGMENTS[0], conflict) if passages else (missing_text, FRAGMENTS[1])
    worker, _, repository, model, notify = setup_worker([report], (candidate,), fragments)

    assert await worker.run_once()

    model.write.assert_awaited_once()
    model.verify.assert_awaited_once()
    repository.complete.assert_not_awaited()
    result = notify.await_args.args[0]
    assert result.status == JobStatus.FAILED
    assert result.text is None
    assert result.grounding[0].validated
    assert result.grounding[0].report == report


@pytest.mark.parametrize("report", [
    verified(claim_evidence=(Evidence(source_number=9, quote=CITATION.quote),)),
    verified(claim_evidence=(Evidence(source_number=1, quote="назначен на 12 мая"),)),
    verified(fact_evidence=(Evidence(source_number=2, quote="Пилот продлится"),)),
    GroundingReport(claims=verified().claims, facts=()),
    GroundingReport(claims=verified().claims, facts=verified().facts * 2),
])
async def test_invalid_evidence_or_incomplete_requirements_never_accepts_draft(report):
    worker, _, repository, model, notify = setup_worker([report])

    assert await worker.run_once()

    model.verify.assert_awaited_once()
    repository.complete.assert_not_awaited()
    result = notify.await_args.args[0]
    assert result.status == JobStatus.FAILED
    assert result.grounding[0].report == report
    assert not result.grounding[0].validated


async def test_unsupported_claim_gets_only_one_correction_even_with_a_real_quote():
    unsupported = verified().model_copy(update={"claims": (ClaimFinding(
        claim="Проект запустят 12 мая", status=FindingStatus.UNSUPPORTED,
        evidence=(CITATION,), question=None,
    ),)})
    reviewed = GroundedCandidate(
        text="Проект запустят 12 мая. Пилот продлится две недели.", evidence=(CITATION,), questions=(),
    )
    worker, _, repository, model, notify = setup_worker([unsupported, unsupported], (reviewed, reviewed))

    assert await worker.run_once()

    assert model.write.await_count == 2
    assert model.verify.await_count == 2
    assert model.write.await_args.kwargs["revision"].report == unsupported
    repository.complete.assert_not_awaited()
    result = notify.await_args.args[0]
    assert len(result.grounding) == 2


async def test_verifier_error_keeps_candidate_and_shows_technical_failure():
    worker, _, repository, _, notify = setup_worker([GenerationError("Сбой проверки по материалам.")])

    assert await worker.run_once()

    repository.complete.assert_not_awaited()
    result = notify.await_args.args[0]
    assert result.error == "Сбой проверки по материалам."
    assert result.grounding[0].candidate == CANDIDATE
    assert result.grounding[0].report is None


async def test_corrected_draft_is_saved_only_after_a_second_verification():
    bad = GroundedCandidate(text="Проект запустят 12 мая.", evidence=(), questions=())
    first = verified().model_copy(update={"claims": (ClaimFinding(
        claim="Проект запустят 12 мая.", status=FindingStatus.UNSUPPORTED,
        evidence=(CITATION,), question=None,
    ),)})
    worker, job, repository, model, notify = setup_worker([first, verified()], (bad, CANDIDATE))

    assert await worker.run_once()

    assert model.write.await_count == 2
    assert model.verify.await_count == 2
    repository.fail.assert_not_awaited()
    assert model.verify.await_args.args[0] == job.request
    result = notify.await_args.args[0]
    assert result.status == JobStatus.READY
    assert result.text == "Проект запустят 10 мая.\nПилот продлится две недели."
    assert len(result.grounding) == 2
    assert result.grounding[-1].report == verified()


async def test_required_facts_do_not_replace_checks_of_draft_claims():
    report = GroundingReport(claims=(), facts=verified().facts)
    worker, _, repository, model, _ = setup_worker([report, report], (CANDIDATE, CANDIDATE))

    assert await worker.run_once()

    assert model.write.await_count == 2
    repository.complete.assert_not_awaited()


async def test_verifier_claim_must_reference_actual_draft_text():
    report = verified().model_copy(update={"claims": (ClaimFinding(
        claim="Участие стоит 500 рублей.", status=FindingStatus.SUPPORTED,
        evidence=(CITATION,), question=None,
    ),)})
    worker, _, repository, _, notify = setup_worker([report])

    assert await worker.run_once()

    repository.complete.assert_not_awaited()
    assert not notify.await_args.args[0].grounding[0].validated


async def test_empty_candidate_cannot_produce_verified_claims():
    report = GroundingReport(
        claims=verified().claims,
        facts=(FactFinding(
            number=1, status=FindingStatus.MISSING, evidence=(), question="Когда начнётся пилот?",
        ),),
    )
    empty = GroundedCandidate(text="", evidence=(), questions=())
    worker, _, repository, _, notify = setup_worker([report], (empty,))

    assert await worker.run_once()

    repository.complete.assert_not_awaited()
    assert not notify.await_args.args[0].grounding[0].validated
