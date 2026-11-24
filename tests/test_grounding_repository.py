from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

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
from src.application.models import DraftRequest, JobStatus, RequestConflict
from src.repository.postgres import PostgresDraftRepository


pytestmark = pytest.mark.asyncio
EDITOR = 1001
SOURCE_TEXT = "  Занятие начнётся 14 мая.\nВход свободный.  "
BODY = "Занятие начнётся 14 мая."


@pytest.fixture
def request_with_materials():
    return DraftRequest(
        "Занятие в школе",
        "Жители района",
        1,
        200,
        materials=MaterialSet(
            fragments=(
                SourceFragment(number=1, label="Объявление школы", text=SOURCE_TEXT, origin="Стенд школы"),
                SourceFragment(number=2, label="Памятка", text="Занятие пройдёт на первом этаже."),
            ),
            facts=(RequiredFact(number=1, text="Дата занятия", source_number=1),),
        ),
    )


@pytest.fixture
def rounds():
    evidence = (Evidence(source_number=1, quote=BODY),)
    rejected = GroundingRound(
        candidate=GroundedCandidate(text="Занятие начнётся 15 мая.", evidence=(), questions=()),
        report=GroundingReport(
            claims=(
                ClaimFinding(
                    claim="Занятие начнётся 15 мая.",
                    status=FindingStatus.UNSUPPORTED,
                    evidence=evidence,
                    question=None,
                ),
            ),
            facts=(FactFinding(number=1, status=FindingStatus.UNSUPPORTED, evidence=evidence, question=None),),
        ),
        validated=True,
    )
    accepted = GroundingRound(
        candidate=GroundedCandidate(text=BODY, evidence=evidence, questions=()),
        report=GroundingReport(
            claims=(ClaimFinding(claim=BODY, status=FindingStatus.SUPPORTED, evidence=evidence, question=None),),
            facts=(FactFinding(number=1, status=FindingStatus.SUPPORTED, evidence=evidence, question=None),),
        ),
        validated=True,
    )
    return rejected, accepted


async def test_duplicate_submit_preserves_original_snapshot(repository, request_with_materials):
    drafts, engine = repository
    request_id = uuid4()
    await drafts.submit(request_id, EDITOR, request_with_materials)

    reopened = PostgresDraftRepository(engine)
    original = await reopened.submit(request_id, EDITOR, request_with_materials)
    materials = request_with_materials.materials
    corrected_fragment = materials.fragments[0].model_copy(update={"text": "Занятие начнётся 15 мая."})
    corrected = replace(
        request_with_materials,
        materials=materials.model_copy(update={"fragments": (corrected_fragment, materials.fragments[1])}),
    )
    with pytest.raises(RequestConflict):
        await reopened.submit(request_id, EDITOR, corrected)

    assert await reopened.get(EDITOR, request_id) == original
    assert original.request.materials.fragments[0].text == SOURCE_TEXT

    corrected_id = uuid4()
    await reopened.submit(corrected_id, EDITOR, corrected)
    assert (await reopened.get(EDITOR, corrected_id)).request == corrected
    assert (await reopened.get(EDITOR, request_id)).request == request_with_materials


async def test_successful_draft_restores_rounds_and_references_verified_attempt(
    repository, request_with_materials, rounds
):
    drafts, engine = repository
    queued = await drafts.submit(uuid4(), EDITOR, request_with_materials)
    running = await drafts.claim_next()
    assert running is not None
    assert running.request == request_with_materials

    ready = await drafts.complete(running, BODY, grounding=rounds)
    assert ready is not None
    assert ready.status == JobStatus.READY
    assert ready.text == BODY
    assert ready.grounding == rounds

    reopened = PostgresDraftRepository(engine)
    assert await reopened.get(EDITOR, queued.id) == ready
    assert await reopened.list_recent(EDITOR) == [ready]
    async with engine.connect() as connection:
        audit = await connection.scalar(
            text(
                "SELECT a.grounding FROM draft_versions AS v "
                "JOIN draft_attempts AS a ON a.request_id = v.request_id AND a.attempt = v.attempt "
                "WHERE v.request_id = :id"
            ),
            {"id": queued.id},
        )
    assert audit[0]["report"]["facts"][0]["status"] == "unsupported"
    assert audit[1]["report"]["facts"][0]["evidence"] == [{"source_number": 1, "quote": BODY}]


async def test_failed_attempt_retains_diagnostics_without_creating_a_draft(repository, request_with_materials, rounds):
    drafts, engine = repository
    queued = await drafts.submit(uuid4(), EDITOR, request_with_materials)
    running = await drafts.claim_next()
    assert running is not None
    diagnostics = (
        rounds[0],
        GroundingRound(candidate=GroundedCandidate(text=BODY, evidence=(), questions=())),
    )

    failed = await drafts.fail(running, "Сбой проверки", grounding=diagnostics)
    assert failed is not None
    assert failed.status == JobStatus.FAILED
    assert failed.error == "Сбой проверки"
    assert failed.grounding == diagnostics
    assert failed.text is None
    assert failed.draft_number is None
    assert await PostgresDraftRepository(engine).get(EDITOR, queued.id) == failed


async def test_retry_uses_the_same_snapshot_and_keeps_each_attempt_audit(repository, request_with_materials, rounds):
    drafts, engine = repository
    queued = await drafts.submit(uuid4(), EDITOR, request_with_materials)
    first = await drafts.claim_next()
    assert first is not None
    await drafts.fail(first, "Не подтверждена дата", grounding=rounds[:1])
    second_queued = await drafts.retry(EDITOR, queued.id)
    assert second_queued is not None
    assert second_queued.grounding == ()
    assert second_queued.request == request_with_materials

    second = await drafts.claim_next()
    assert second is not None
    assert second.attempt == 2
    assert second.grounding == ()
    assert await drafts.fail(first, "Запоздалая ошибка", grounding=rounds) is None
    assert await drafts.complete(first, "Запоздалый результат", grounding=rounds) is None
    assert await drafts.get(EDITOR, queued.id) == second
    ready = await drafts.complete(second, BODY, grounding=rounds[1:])
    assert ready is not None
    assert ready.grounding == rounds[1:]

    async with engine.connect() as connection:
        saved = await connection.execute(
            text(
                "SELECT attempt, status, grounding -> 0 -> 'candidate' ->> 'text' "
                "FROM draft_attempts WHERE request_id = :id ORDER BY attempt"
            ),
            {"id": queued.id},
        )
        assert saved.all() == [(1, "failed", "Занятие начнётся 15 мая."), (2, "ready", BODY)]


async def test_failed_version_insert_rolls_back_grounding(repository, request_with_materials, rounds):
    drafts, engine = repository
    queued = await drafts.submit(uuid4(), EDITOR, request_with_materials)
    running = await drafts.claim_next()
    assert running is not None
    async with engine.begin() as connection:
        await connection.execute(text("ALTER TABLE draft_versions ADD CHECK (body <> 'Версия не сохранится')"))

    with pytest.raises(IntegrityError):
        await drafts.complete(running, "Версия не сохранится", grounding=rounds)

    assert await drafts.get(EDITOR, queued.id) == running
    ready = await drafts.complete(running, BODY, grounding=rounds)
    assert ready is not None
    assert ready.grounding == rounds


async def test_migration_preserves_drafts_created_before_materials(repository):
    drafts, engine = repository
    config = Config(Path(__file__).resolve().parents[1] / "alembic.ini")
    request_id = uuid4()

    def downgrade(connection):
        config.attributes["connection"] = connection
        command.downgrade(config, "0001_draft_jobs")
        inspector = inspect(connection)
        assert "materials" not in {column["name"] for column in inspector.get_columns("draft_requests")}
        assert "grounding" not in {column["name"] for column in inspector.get_columns("draft_attempts")}

    def upgrade(connection):
        config.attributes["connection"] = connection
        command.upgrade(config, "head")

    async with engine.begin() as connection:
        await connection.run_sync(downgrade)
        await connection.execute(
            text(
                "INSERT INTO draft_requests (id, editor_id, topic, audience, language, min_chars, max_chars, "
                "current_attempt) VALUES (:id, :editor, 'Тема', 'Аудитория', 'ru', 1, 200, 1)"
            ),
            {"id": request_id, "editor": EDITOR},
        )
        await connection.execute(
            text("INSERT INTO draft_attempts (request_id, attempt, status) VALUES (:id, 1, 'ready')"),
            {"id": request_id},
        )
        await connection.execute(text("INSERT INTO drafts (request_id) VALUES (:id)"), {"id": request_id})
        await connection.execute(
            text(
                "INSERT INTO draft_versions (request_id, version, attempt, source, body) "
                "VALUES (:id, 1, 1, 'model', :body)"
            ),
            {"id": request_id, "body": BODY},
        )

    async with engine.begin() as connection:
        await connection.run_sync(upgrade)
        assert await connection.scalar(
            text("SELECT materials IS NULL FROM draft_requests WHERE id = :id"), {"id": request_id},
        )
        assert await connection.scalar(
            text("SELECT grounding IS NULL FROM draft_attempts WHERE request_id = :id"), {"id": request_id},
        )

    old = await drafts.get(EDITOR, request_id)
    assert old is not None
    assert old.request == DraftRequest("Тема", "Аудитория", 1, 200)
    assert old.request.materials is None
    assert old.grounding == ()
    assert old.status == JobStatus.READY
    assert old.text == BODY
