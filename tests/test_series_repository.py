import asyncio
import json
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

from src.application.grounding_models import MaterialSet, SourceFragment
from src.application.models import DraftRequest, JobStatus, RequestConflict
from src.application.series_models import SeriesPlan, SeriesPostPlan, SeriesProfile
from src.repository.postgres import PostgresDraftRepository


pytestmark = pytest.mark.asyncio
EDITOR = 1001


def materials(body: str) -> MaterialSet:
    return MaterialSet(fragments=(SourceFragment(number=1, label="Памятка", text=body),))


@pytest.fixture
def plan():
    topics = ("Деревья", "Кусты", "Цветы", "Травы", "Ягоды")
    positions = ((topic, angle) for topic in topics for angle in ("Выбор", "Уход"))
    return SeriesPlan(
        profile=SeriesProfile(theme="Сад", audience="Начинающие садоводы", rules="Давать примеры"),
        min_chars=1,
        max_chars=200,
        posts=tuple(
            SeriesPostPlan(
                number=number,
                topic=topic,
                angle=angle,
                contribution=f"Пример {number}",
                materials=materials("Исходный источник") if number == 6 else None,
            )
            for number, (topic, angle) in enumerate(positions, start=1)
        ),
    )


async def test_series_submission_is_idempotent_and_private(repository, plan):
    drafts, _ = repository
    series_id = uuid4()
    initial, duplicate = await asyncio.gather(
        drafts.submit_series(series_id, EDITOR, plan),
        drafts.submit_series(series_id, EDITOR, plan),
    )

    assert initial == duplicate == await drafts.get_series(EDITOR, series_id)
    assert initial.profile == plan.profile
    assert [post.number for post in initial.posts] == list(range(1, 11))
    assert {post.job.status for post in initial.posts} == {JobStatus.QUEUED}
    assert [post.job.series_number for post in initial.posts] == list(range(1, 11))
    assert {post.job.series_id for post in initial.posts} == {series_id}
    assert len({post.job.id for post in initial.posts}) == 10
    assert {job.series_id for job in await drafts.list_recent(EDITOR)} == {series_id}
    assert (await drafts.list_series(EDITOR))[0].ready_count == 0
    assert await drafts.get_series(EDITOR + 1, series_id) is None
    assert await drafts.list_series(EDITOR + 1) == []
    assert await drafts.resume_series(EDITOR + 1, series_id, 1, 1) is None
    assert await drafts.update_series_materials(EDITOR + 1, series_id, 1, 1, materials("Чужая правка")) is None

    with pytest.raises(RequestConflict):
        await drafts.submit_series(series_id, EDITOR + 1, plan)
    edited_post = plan.posts[0].model_copy(update={"contribution": "Другой пример"})
    with pytest.raises(RequestConflict):
        await drafts.submit_series(series_id, EDITOR, plan.model_copy(update={"posts": (edited_post, *plan.posts[1:])}))


async def test_series_submission_rolls_back_requests_if_a_position_cannot_be_saved(repository, plan):
    drafts, engine = repository
    series_id = uuid4()
    async with engine.begin() as connection:
        await connection.execute(text("ALTER TABLE series_posts ADD CHECK (number <> 6)"))

    with pytest.raises(IntegrityError):
        await drafts.submit_series(series_id, EDITOR, plan)

    assert await drafts.get_series(EDITOR, series_id) is None
    assert await drafts.list_series(EDITOR) == []
    assert await drafts.list_recent(EDITOR) == []
    assert await drafts.claim_next() is None


async def test_series_claims_prior_pinned_versions_and_stops_on_failed_sixth_post(repository, plan):
    drafts, engine = repository
    series_id = uuid4()
    await drafts.submit_series(series_id, EDITOR, plan)

    pinned_ids = []
    for number in range(1, 11):
        first, second = await asyncio.gather(drafts.claim_next(), drafts.claim_next())
        claims = [job for job in (first, second) if job is not None]
        assert len(claims) == 1
        running = claims[0]
        if number == 6:
            assert running.series_number == 6
            failed_sixth = running
            await drafts.fail(running, "Не хватает сведений")
            assert await drafts.claim_next() is None
            async with engine.connect() as connection:
                failed_history = await connection.scalar(
                    text(
                        "SELECT series_history_version_ids FROM draft_attempts "
                        "WHERE request_id = :id AND attempt = 1"
                    ), {"id": running.id},
                )
            assert failed_history == pinned_ids

            drafts = PostgresDraftRepository(engine)
            failed = await drafts.get_series(EDITOR, series_id)
            assert failed.first_unfinished.job.error == "Не хватает сведений"
            assert [post.job.text for post in failed.posts[:5]] == [f"Текст {index}" for index in range(1, 6)]
            assert (await drafts.list_series(EDITOR))[0].ready_count == 5

            resume_one, resume_two = await asyncio.gather(
                drafts.resume_series(EDITOR, series_id, 6, 1),
                drafts.resume_series(EDITOR, series_id, 6, 1),
            )
            assert resume_one.first_unfinished.job.attempt == resume_two.first_unfinished.job.attempt == 2

            running = await drafts.claim_next()
            assert running is not None
            await drafts.fail(running, "Возникла ещё одна ошибка")
            stale = await drafts.resume_series(EDITOR, series_id, 6, 1)
            assert stale.first_unfinished.job.attempt == 2
            assert stale.first_unfinished.job.status == JobStatus.FAILED
            assert await drafts.claim_next() is None

            await drafts.resume_series(EDITOR, series_id, 6, 2)
            running = await drafts.claim_next()
            assert running is not None
            assert running.attempt == 3
            assert await drafts.complete(failed_sixth, "Запоздалый результат") is None

        context = running.series_context
        assert context is not None
        assert context.profile == plan.profile
        assert context.number == running.series_number == number
        assert context.angle == plan.posts[number - 1].angle
        assert context.contribution == f"Пример {number}"
        assert [post.number for post in context.history] == list(range(1, number))
        assert [post.version_id for post in context.history] == pinned_ids
        assert [post.text for post in context.history] == [f"Текст {index}" for index in range(1, number)]

        async with engine.connect() as connection:
            saved = await connection.scalar(
                text("SELECT series_history_version_ids FROM draft_attempts WHERE request_id = :id AND attempt = :n"),
                {"id": running.id, "n": running.attempt},
            )
        assert saved == pinned_ids

        ready = await drafts.complete(running, f"Текст {number}")
        assert ready is not None
        assert ready.text == f"Текст {number}"
        async with engine.begin() as connection:
            pin, initial_version = (await connection.execute(
                text(
                    "SELECT p.accepted_version_id, v.id FROM series_posts p "
                    "JOIN draft_versions v ON v.request_id = p.request_id AND v.version = 1 "
                    "WHERE p.request_id = :id"
                ), {"id": running.id},
            )).one()
            # Simulate a later edit to prove that the next position uses the pinned version.
            await connection.execute(
                text(
                    "INSERT INTO draft_versions (request_id, version, attempt, source, body) "
                    "VALUES (:id, 2, :n, 'editor', 'Изменённый текст')"
                ), {"id": running.id, "n": running.attempt},
            )
        assert pin == initial_version
        pinned_ids.append(pin)

    final = await drafts.get_series(EDITOR, series_id)
    assert final.first_unfinished is None
    assert (await drafts.list_series(EDITOR))[0].ready_count == 10
    assert await drafts.claim_next() is None


async def test_series_completion_rolls_back_if_pin_cannot_be_saved(repository, plan):
    drafts, engine = repository
    series_id = uuid4()
    await drafts.submit_series(series_id, EDITOR, plan)
    running = await drafts.claim_next()
    async with engine.begin() as connection:
        await connection.execute(text("ALTER TABLE series_posts ADD CHECK (accepted_version_id IS NULL)"))

    with pytest.raises(IntegrityError):
        await drafts.complete(running, "Текст, который не удастся закрепить")

    first = await drafts.get(EDITOR, running.id)
    assert first.status == JobStatus.RUNNING
    assert first.text is None
    assert first.draft_number is None
    assert await drafts.claim_next() is None


async def test_series_material_updates_create_snapshots_and_plain_retry_preserves_them(repository, plan):
    drafts, engine = repository
    series_id = uuid4()
    await drafts.submit_series(series_id, EDITOR, plan)
    for _ in range(5):
        await drafts.complete(await drafts.claim_next(), "Готовый текст")

    running = await drafts.claim_next()
    await drafts.interrupt_running()
    corrected = materials("Новый источник")
    updated = await drafts.update_series_materials(EDITOR, series_id, 6, 1, corrected)
    assert updated.first_unfinished.job.attempt == 2
    assert updated.first_unfinished.job.request.materials == corrected
    assert await drafts.complete(running, "Запоздалый текст") is None

    second = await drafts.claim_next()
    assert second.request.materials == corrected
    await drafts.fail(second, "Ошибка проверки")
    stale = await drafts.update_series_materials(EDITOR, series_id, 6, 1, materials("Устаревшая правка"))
    assert stale.first_unfinished.job.attempt == 2
    assert stale.first_unfinished.job.request.materials == corrected
    reopened = await drafts.submit_series(series_id, EDITOR, plan)
    assert reopened == stale

    changed_post = plan.posts[5].model_copy(update={"materials": corrected})
    changed_plan = plan.model_copy(update={"posts": (*plan.posts[:5], changed_post, *plan.posts[6:])})
    with pytest.raises(RequestConflict):
        await drafts.submit_series(series_id, EDITOR, changed_plan)

    # A direct retry of a later position may be requested after a stale standalone action.
    seventh_id = updated.posts[6].job.id
    async with engine.begin() as connection:
        await connection.execute(
            text("UPDATE draft_attempts SET status = 'interrupted' WHERE request_id = :id"),
            {"id": seventh_id},
        )
    blocked = await drafts.retry(EDITOR, seventh_id)
    assert blocked.attempt == 1
    assert blocked.status == JobStatus.INTERRUPTED

    retried = await drafts.retry(EDITOR, second.id)
    assert retried.attempt == 3
    assert retried.request.materials == corrected
    async with engine.connect() as connection:
        snapshots = (await connection.execute(
            text(
                "SELECT a.attempt, r.materials -> 'fragments' -> 0 ->> 'text', "
                "a.materials_override -> 'fragments' -> 0 ->> 'text' "
                "FROM draft_attempts a JOIN draft_requests r ON r.id = a.request_id "
                "WHERE a.request_id = :id ORDER BY a.attempt"
            ), {"id": second.id},
        )).all()
    assert snapshots == [
        (1, "Исходный источник", None),
        (2, "Исходный источник", "Новый источник"),
        (3, "Исходный источник", "Новый источник"),
    ]


async def test_migration_preserves_existing_grounded_data_and_standalone_retry(repository):
    drafts, engine = repository
    config = Config(Path(__file__).resolve().parents[1] / "alembic.ini")
    request_id = uuid4()

    def migrate(connection, revision, direction):
        config.attributes["connection"] = connection
        direction(config, revision)

    async with engine.begin() as connection:
        await connection.run_sync(migrate, "0002_grounded_drafts", command.downgrade)
        await connection.execute(
            text(
                "INSERT INTO draft_requests (id, editor_id, topic, audience, language, min_chars, max_chars, "
                "current_attempt, materials) VALUES (:id, :editor, 'Тема', 'Аудитория', 'ru', 1, 200, 1, "
                "CAST(:materials AS jsonb))"
            ),
            {
                "id": request_id,
                "editor": EDITOR,
                "materials": json.dumps({"fragments": [{"number": 1, "label": "Памятка", "text": "Материал до миграции"}]}),
            },
        )
        await connection.execute(
            text("INSERT INTO draft_attempts (request_id, attempt, status) VALUES (:id, 1, 'interrupted')"),
            {"id": request_id},
        )

    async with engine.begin() as connection:
        await connection.run_sync(migrate, "head", command.upgrade)
        assert (await connection.execute(
            text(
                "SELECT series_history_version_ids, materials_override FROM draft_attempts WHERE request_id = :id"
            ), {"id": request_id},
        )).one() == (None, None)

    old = await drafts.get(EDITOR, request_id)
    assert old.request == DraftRequest("Тема", "Аудитория", 1, 200, materials=materials("Материал до миграции"))
    assert old.series_id is old.series_number is old.series_context is None
    await drafts.retry(EDITOR, request_id)
    running = await drafts.claim_next()
    assert running.request == old.request
    assert running.attempt == 2
    assert running.series_context is None
    ready = await drafts.complete(running, "Обычный пост")
    assert ready.text == "Обычный пост"


async def test_migration_refuses_downgrade_with_existing_series(repository, plan):
    drafts, engine = repository
    series_id = uuid4()
    initial = await drafts.submit_series(series_id, EDITOR, plan)
    config = Config(Path(__file__).resolve().parents[1] / "alembic.ini")

    def downgrade(connection):
        config.attributes["connection"] = connection
        command.downgrade(config, "0002_grounded_drafts")

    async with engine.connect() as connection:
        before = await connection.scalar(text("SELECT version_num FROM alembic_version"))

    with pytest.raises(DBAPIError, match="Cannot downgrade while blog series exist"):
        async with engine.begin() as connection:
            await connection.run_sync(downgrade)

    async with engine.connect() as connection:
        assert await connection.scalar(text("SELECT version_num FROM alembic_version")) == before
    assert await drafts.get_series(EDITOR, series_id) == initial
    running = await drafts.claim_next()
    assert running.series_number == 1
    assert await drafts.claim_next() is None
