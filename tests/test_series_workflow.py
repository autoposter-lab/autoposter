from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from src.application.drafts import DraftWorker
from src.application.grounding_models import (
    ClaimFinding, Evidence, FindingStatus, GroundedCandidate, GroundingReport, MaterialSet, SourceFragment,
)
from src.application.models import DraftJob, GenerationResult, JobStatus
from src.application.series_models import SeriesContext, SeriesHistoryPost, SeriesPlan, SeriesPostPlan, SeriesProfile


PROFILE = SeriesProfile(theme="Сад на балконе", audience="Новички", rules="Давать конкретные советы.")
POSTS = tuple(
    SeriesPostPlan(number=number, topic=f"Тема {(number + 1) // 2}", angle=f"Вопрос {number}", contribution=f"Совет {number}")
    for number in range(1, 11)
)
PLAN = SeriesPlan(profile=PROFILE, min_chars=10, max_chars=120, posts=POSTS)
HISTORY = (
    SeriesHistoryPost(number=1, version_id=11, topic="Тема 1", angle="Вопрос 1", text="Готовый первый пост."),
    SeriesHistoryPost(number=2, version_id=21, topic="Тема 1", angle="Вопрос 2", text="Готовый второй пост."),
)
CONTEXT = SeriesContext(profile=PROFILE, number=3, angle="Вопрос 3", contribution="Совет 3", history=HISTORY)


@pytest.mark.parametrize("posts", [
    POSTS[:9],
    (*POSTS[:9], POSTS[9].model_copy(update={"number": 9})),
    (POSTS[0], POSTS[1].model_copy(update={"angle": "  ВОПРОС 1  "}), *POSTS[2:]),
    (*POSTS[:9], POSTS[9].model_copy(update={"topic": "Шестая тема"})),
])
def test_series_plan_validates_numbering_topics_and_distinct_angles(posts):
    with pytest.raises(ValidationError):
        SeriesPlan(profile=PROFILE, min_chars=10, max_chars=120, posts=posts)


def make_worker(*, materials=None):
    post = POSTS[2].model_copy(update={"materials": materials})
    job = DraftJob(
        id=uuid4(), editor_id=123, request=PLAN.request_for(post), attempt=1, status=JobStatus.RUNNING,
        series_id=uuid4(), series_number=3, series_context=CONTEXT,
    )
    repository = AsyncMock()
    repository.claim_next.return_value = job
    repository.complete.return_value = replace(job, status=JobStatus.READY)
    plain = AsyncMock()
    grounded = AsyncMock()
    notify = AsyncMock()
    worker = DraftWorker(
        repository, plain, notify, prompt_version="test-free", model_name="test", grounding=grounded,
    )
    return worker, job, repository, plain, grounded


async def test_worker_passes_pinned_history_to_a_free_series_draft():
    worker, job, repository, plain, _ = make_worker()
    plain.generate.return_value = GenerationResult("Новый третий пост.", "test")

    assert await worker.run_once()

    plain.generate.assert_awaited_once_with(job.request, previous_text=None, series=CONTEXT)
    repository.complete.assert_awaited_once_with(job, "Новый третий пост.")


async def test_worker_gives_series_history_to_writer_only_in_grounded_mode():
    text = "На балконе растёт мята."
    materials = MaterialSet(fragments=(SourceFragment(number=1, label="Описание", text=text),))
    worker, job, repository, plain, grounded = make_worker(materials=materials)
    citation = Evidence(source_number=1, quote=text)
    grounded.write.return_value = GroundedCandidate(text=text, evidence=(citation,), questions=())
    grounded.verify.return_value = GroundingReport(
        claims=(ClaimFinding(claim=text, status=FindingStatus.SUPPORTED, evidence=(citation,), question=None),),
        facts=(),
    )

    assert await worker.run_once()

    grounded.write.assert_awaited_once_with(job.request, revision=None, correction=None, series=CONTEXT)
    grounded.verify.assert_awaited_once_with(job.request, text)
    plain.generate.assert_not_awaited()
    assert repository.complete.await_args.args == (job, text)
