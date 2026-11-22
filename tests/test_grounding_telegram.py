from dataclasses import replace
from uuid import uuid4

import pytest

from src.application.grounding_models import (
    ClaimFinding,
    Evidence,
    FactFinding,
    FindingStatus,
    GroundedCandidate,
    GroundingReport,
    GroundingRound,
    MaterialSet,
    RequiredFact,
    SourceFragment,
)
from src.application.models import DraftJob, DraftRequest, JobStatus
from src.bot.telegram import notify_result
from test_telegram import Telegram


@pytest.fixture
def telegram():
    return Telegram()


async def _start_grounded(telegram):
    for text in ("/grounded", "Праздник", "Жители района", "20-3800"):
        await telegram.message(text)


def _grounded_job(status, *rounds):
    materials = MaterialSet(
        fragments=(
            SourceFragment(number=1, label="Объявление", origin="https://example.test/a", text="Начало в 10:00"),
            SourceFragment(number=2, label="Памятка", origin="Оргкомитет", text="Начало в 11:00"),
        ),
        facts=(
            RequiredFact(number=1, text="Время начала"),
            RequiredFact(number=2, text="День проведения"),
        ),
    )
    return DraftJob(
        uuid4(), 1, DraftRequest("Праздник", "Жители района", 20, 3800, materials=materials),
        1, status, draft_number=4 if status == JobStatus.READY else None,
        text="Одобренный <текст> 😀" if status == JobStatus.READY else None,
        error="Уточни материалы." if status == JobStatus.FAILED else None, grounding=rounds,
    )


def _round(report, *, validated):
    return GroundingRound(
        candidate=GroundedCandidate(
            text="Отклонённый текст целиком", evidence=(), questions=("Вопрос автора черновика?",),
        ),
        report=report,
        validated=validated,
    )


async def test_grounded_submission_rejects_bad_input_and_preserves_exact_source(telegram):
    await telegram.message("/start")
    assert "/grounded" in telegram.session.messages[-1].text
    await _start_grounded(telegram)
    await telegram.message("/facts")
    assert "хотя бы один" in telegram.session.messages[-1].text
    await telegram.message("/source 2 | Объявление\nНачало в 10:00")
    assert "номер 1" in telegram.session.messages[-1].text
    await telegram.message("/source 1 | Объявление\n   ")
    assert "непустой текст" in telegram.session.messages[-1].text
    source_text = "  Начало <праздника> в 10:00\n\n" + "😀" * 2000 + "\n  "
    await telegram.message("/source 1 | Объявление | https://example.test/a\n" + source_text)
    await telegram.message("/facts")
    await telegram.message("/fact 1 4\nВремя начала")
    assert "существующего фрагмента" in telegram.session.messages[-1].text
    await telegram.message("/fact 1 1\nВремя начала")
    await telegram.message("/done")
    assert telegram.repository.jobs == {}
    confirmation = telegram.button("Подтвердить")
    await telegram.click(confirmation)
    job = next(iter(telegram.repository.jobs.values()))
    assert job.request.materials.fragments[0].text == source_text
    assert job.request.materials.fragments[0].origin == "https://example.test/a"
    assert job.request.materials.facts == (RequiredFact(number=1, text="Время начала", source_number=1),)

    snapshot = telegram.button("Исходные материалы")
    count_before = len(telegram.session.messages)
    await telegram.click(snapshot)
    messages = telegram.session.messages[count_before:]
    assert source_text in "".join(method.text for method in messages)
    assert all(len(method.text.encode("utf-16-le")) // 2 <= 4096 for method in messages)
    assert all(method.parse_mode is None for method in messages)


async def test_revision_requires_owner_and_new_confirmation_preserves_old_snapshot(telegram):
    await _start_grounded(telegram)
    await telegram.message("/source 1 | Объявление\nНачало в 10:00")
    await telegram.message("/facts")
    await telegram.message("/fact 1 1\nВремя начала")
    await telegram.message("/done")
    old_confirmation = telegram.button("Подтвердить")
    await telegram.click(old_confirmation)
    old = next(iter(telegram.repository.jobs.values()))
    revision = telegram.button("Уточнить материалы")
    snapshot = telegram.button("Исходные материалы")
    count_before = len(telegram.session.messages)
    for callback in (revision, snapshot):
        await telegram.click(callback, editor_id=3)
        await telegram.click(callback, chat_type="supergroup")
    assert len(telegram.session.messages) == count_before
    await telegram.click(revision, editor_id=2)
    assert "не найдено" in telegram.session.messages[-1].text
    await telegram.click(snapshot, editor_id=2)
    assert "не найдено" in telegram.session.messages[-1].text

    await telegram.click(revision)
    await telegram.message("/source 1 | Новое объявление\nНачало в 12:00")
    await telegram.message("/source 2 | Памятка | Оргкомитет\nВход свободный")
    await telegram.message("/facts")
    await telegram.message("/done")
    new_confirmation = telegram.button("Подтвердить")
    assert new_confirmation != old_confirmation
    await telegram.click(old_confirmation)
    assert list(telegram.repository.jobs.values()) == [old]
    await telegram.click(new_confirmation)
    revised = next(job for job in telegram.repository.jobs.values() if job.id != old.id)
    assert revised.request.topic == old.request.topic
    assert revised.request.audience == old.request.audience
    assert revised.request.min_chars == old.request.min_chars
    assert revised.request.max_chars == old.request.max_chars
    assert revised.request.materials.facts == old.request.materials.facts
    assert [fragment.text for fragment in revised.request.materials.fragments] == [
        "Начало в 12:00", "Вход свободный",
    ]
    assert telegram.repository.jobs[1, old.id].request.materials.fragments[0].text == "Начало в 10:00"
    await telegram.message("/drafts")
    assert len(telegram.session.messages[-1].reply_markup.inline_keyboard) == 2


async def test_cancelled_grounded_form_cannot_be_submitted(telegram):
    await _start_grounded(telegram)
    await telegram.message("/source 1 | Объявление\nНачало в 10:00")
    await telegram.message("/facts")
    await telegram.message("/done")
    confirmation = telegram.button("Подтвердить")
    await telegram.message("/cancel")
    await telegram.click(confirmation)
    assert telegram.repository.jobs == {}


async def test_ready_text_is_separate_from_last_validated_report(telegram):
    initial = _round(GroundingReport(claims=(), facts=(
        FactFinding(number=1, status=FindingStatus.MISSING, evidence=(), question="Старый вопрос?"),
    )), validated=True)
    final = _round(GroundingReport(
        claims=(
            ClaimFinding(claim="Указано время начала", status=FindingStatus.SUPPORTED, evidence=(
                Evidence(source_number=1, quote="в 10:00"),
            ), question=None),
        ),
        facts=(
            FactFinding(number=1, status=FindingStatus.SUPPORTED, evidence=(
                Evidence(source_number=1, quote="Начало в 10:00"),
            ), question=None),
            FactFinding(number=2, status=FindingStatus.SUPPORTED, evidence=(
                Evidence(source_number=1, quote="Начало"),
            ), question=None),
        ),
    ), validated=True)
    job = _grounded_job(JobStatus.READY, initial, final)
    await notify_result(telegram.bot, job)
    messages = [method.text for method in telegram.session.messages]
    assert job.text in messages
    report = "\n".join(message for message in messages if message != job.text)
    for phrase in ("Отчёт", "Время начала", "День проведения", "Указано время начала",
                   "№1", "Начало в 10:00", "Объявление", "https://example.test/a"):
        assert phrase in report
    assert "Старый вопрос?" not in report
    assert "Отклонённый текст целиком" not in report


@pytest.mark.parametrize(
    ("conflict_question", "missing_question", "expected_questions"),
    (
        ("Какое время верно?", "Какой день указан?", ("Какое время верно?", "Какой день указан?")),
        (None, "  ", ("Какие из приведённых сведений верны для пункта «Время начала»?",
                      "Что нужно указать в пункте «День проведения» и какой источник это подтверждает?")),
    ),
)
async def test_failed_attempt_shows_questions_and_conflicting_quotes_from_validated_report(
    telegram, conflict_question, missing_question, expected_questions,
):
    conflict = _round(GroundingReport(claims=(), facts=(
        FactFinding(number=1, status=FindingStatus.CONFLICTING, evidence=(
            Evidence(source_number=1, quote="Начало в 10:00"),
            Evidence(source_number=2, quote="Начало в 11:00"),
        ), question=conflict_question),
        FactFinding(number=2, status=FindingStatus.MISSING, evidence=(), question=missing_question),
    )), validated=True)
    unvalidated = _round(GroundingReport(claims=(), facts=(
        FactFinding(number=1, status=FindingStatus.SUPPORTED, evidence=(
            Evidence(source_number=2, quote="В 12:00"),
        ), question=None),
    )), validated=False)
    job = replace(_grounded_job(JobStatus.FAILED, conflict, unvalidated), text="Неодобренный текст")
    await notify_result(telegram.bot, job)
    messages = "\n".join(method.text for method in telegram.session.messages)
    for phrase in (*expected_questions, "Начало в 10:00",
                   "Начало в 11:00", "Памятка", "Оргкомитет", "№2"):
        assert phrase in messages
    for phrase in ("Неодобренный текст", "Отклонённый текст целиком", "Вопрос автора черновика?", "В 12:00"):
        assert phrase not in messages


async def test_missing_validated_report_never_exposes_unverified_evidence(telegram):
    invalid = _round(GroundingReport(claims=(), facts=(
        FactFinding(number=1, status=FindingStatus.SUPPORTED, evidence=(
            Evidence(source_number=9, quote="Вымышленная цитата"),
        ), question=None),
    )), validated=False)
    job = _grounded_job(JobStatus.FAILED, invalid)
    await notify_result(telegram.bot, job)
    messages = "\n".join(method.text for method in telegram.session.messages)
    assert job.error in messages
    assert "Проверенный отчёт недоступен" in messages
    assert "Вымышленная цитата" not in messages
    assert "Отклонённый текст целиком" not in messages
