from unittest.mock import AsyncMock

from test_telegram import Telegram

from src.application.drafts import DraftService, DraftWorker
from src.application.grounding_models import (
    ClaimFinding, Evidence, FindingStatus, GroundedCandidate, GroundingReport, MaterialSet, SourceFragment,
)
from src.application.models import GenerationError, GenerationResult, JobStatus
from src.application.series_models import SeriesPlan, SeriesPostPlan, SeriesProfile
from src.bot.telegram import build_router
from src.repository.postgres import PostgresDraftRepository


def post_text(number: int) -> str:
    return f"Заметка о саде на балконе номер {number}."


async def test_series_uses_confirmed_context_and_resumes_sixth_post_after_restart(repository):
    drafts, engine = repository
    materials = MaterialSet(fragments=(
        SourceFragment(number=1, label="Описание", text=post_text(3)),
    ))
    posts = tuple(
        SeriesPostPlan(
            number=number, topic=f"Тема {(number + 1) // 2}", angle=f"Вопрос {number}",
            contribution=f"Совет {number}", materials=materials if number == 3 else None,
        )
        for number in range(1, 11)
    )
    plan = SeriesPlan(
        profile=SeriesProfile(theme="Сад на балконе", audience="Читатели", rules="Давать конкретные советы."),
        min_chars=20, max_chars=120, posts=posts,
    )
    editor_id = 1
    telegram = Telegram()

    def connect(repo):
        telegram.service = DraftService(repo)
        telegram.dispatcher = telegram.new_dispatcher(
            lambda draft_service, editors: build_router(draft_service, editors, series_service=repo)
        )

    connect(drafts)
    plan_text = "\n".join(f"{post.number} | {post.topic} | {post.angle} | {post.contribution}" for post in posts)
    for message in (
        "/newseries", plan.profile.theme, plan.profile.audience, plan.profile.rules, "20-120", plan_text,
        "/materials 3", f"/source 1 | Описание\n{post_text(3)}", "/facts", "/done",
    ):
        await telegram.message(message, editor_id=editor_id)
    confirmation = telegram.button("Подтвердить серию")
    await telegram.click(confirmation, editor_id=editor_id)
    await telegram.click(confirmation, editor_id=editor_id)
    summaries = await drafts.list_series(editor_id)
    assert len(summaries) == 1
    series_id = summaries[0].id
    created = await drafts.get_series(editor_id, series_id)
    assert created is not None

    calls: list[int] = []

    def record(request, series):
        assert request == plan.request_for(posts[series.number - 1])
        assert series.profile == plan.profile
        assert series.angle == posts[series.number - 1].angle
        assert series.contribution == posts[series.number - 1].contribution
        assert [post.number for post in series.history] == list(range(1, series.number))
        assert [post.text for post in series.history] == [
            post_text(number) for number in range(1, series.number)
        ]
        assert len({post.version_id for post in series.history}) == len(series.history)
        calls.append(series.number)

    async def generate(request, *, previous_text, series):
        record(request, series)
        if series.number == 6 and calls.count(6) == 1:
            raise GenerationError("Тестовый сбой модели.")
        return GenerationResult(post_text(series.number), "test")

    async def write(request, *, revision, correction, series):
        record(request, series)
        return GroundedCandidate(text=post_text(series.number), evidence=(), questions=())

    async def verify(request, text):
        assert request.materials == materials
        citation = Evidence(source_number=1, quote=text)
        return GroundingReport(
            claims=(ClaimFinding(claim=text, status=FindingStatus.SUPPORTED, evidence=(citation,), question=None),),
            facts=(),
        )

    plain = AsyncMock()
    plain.generate.side_effect = generate
    grounded = AsyncMock()
    grounded.write.side_effect = write
    grounded.verify.side_effect = verify
    notify = AsyncMock()

    def worker(repo):
        return DraftWorker(repo, plain, notify, prompt_version="test", model_name="test", grounding=grounded)

    first = worker(drafts)
    for _ in range(6):
        assert await first.run_once()
    assert not await first.run_once()

    reopened = PostgresDraftRepository(engine)
    await reopened.interrupt_running()
    paused = await reopened.get_series(editor_id, series_id)
    assert paused is not None
    assert [post.job.status for post in paused.posts] == [
        *([JobStatus.READY] * 5), JobStatus.FAILED, *([JobStatus.QUEUED] * 4),
    ]
    assert [post.job.text for post in paused.posts[:5]] == [post_text(number) for number in range(1, 6)]
    assert paused.posts[2].job.grounding[0].validated

    connect(reopened)
    await telegram.message("/series", editor_id=editor_id)
    await telegram.click(telegram.button("Открыть серию 1"), editor_id=editor_id)
    await telegram.click(telegram.button("Открыть 3"), editor_id=editor_id)
    assert any(message.text == post_text(3) for message in telegram.session.messages)
    resume = telegram.button("Продолжить")
    await telegram.click(resume, editor_id=editor_id)
    await telegram.click(resume, editor_id=editor_id)
    second = worker(reopened)
    for _ in range(5):
        assert await second.run_once()
    assert not await second.run_once()

    resulting = await reopened.get_series(editor_id, series_id)
    assert resulting is not None
    assert resulting.first_unfinished is None
    assert [post.job.id for post in resulting.posts] == [post.job.id for post in created.posts]
    assert [post.job.text for post in resulting.posts] == [post_text(number) for number in range(1, 11)]
    assert resulting.posts[5].job.attempt == 2
    assert calls == [1, 2, 3, 4, 5, 6, 6, 7, 8, 9, 10]
