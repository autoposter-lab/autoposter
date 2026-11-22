from dataclasses import replace
from uuid import uuid4

import pytest

from src.application.grounding_models import (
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
from src.application.series_models import SeriesPost, SeriesSummary, SeriesView
from src.bot.telegram import RetryDraft, ReviseMaterials, build_router, notify_result
from test_telegram import Telegram


PLAN_TEXT = "\n".join(
    f"{number} | Тема {(number + 1) // 2} | Ракурс {number} | Вклад {number}"
    for number in range(1, 11)
)


class SeriesStore:
    def __init__(self):
        self.views = {}
        self.plans = {}
        self.submissions = []

    async def submit_series(self, series_id, editor_id, plan):
        self.submissions.append(series_id)
        self.plans[editor_id, series_id] = plan
        self.views[editor_id, series_id] = SeriesView(
            series_id,
            editor_id,
            plan.profile,
            tuple(
                SeriesPost(
                    post.number, post.angle, post.contribution,
                    DraftJob(
                        uuid4(), editor_id, plan.request_for(post), 1, JobStatus.QUEUED,
                        series_id=series_id, series_number=post.number,
                    ),
                )
                for post in plan.posts
            ),
        )
        return self.views[editor_id, series_id]

    async def get_series(self, editor_id, series_id):
        return self.views.get((editor_id, series_id))

    async def list_series(self, editor_id, limit=10):
        return [
            SeriesSummary(view.id, view.profile.theme, sum(post.job.status == JobStatus.READY for post in view.posts))
            for view in self.views.values() if view.editor_id == editor_id
        ][:limit]

    async def resume_series(self, editor_id, series_id, expected_number, expected_attempt):
        return await self.update_series_materials(editor_id, series_id, expected_number, expected_attempt, None)

    async def update_series_materials(self, editor_id, series_id, expected_number, expected_attempt, materials):
        view = await self.get_series(editor_id, series_id)
        if view is None:
            return None
        first = view.first_unfinished
        if (
            first is not None
            and first.number == expected_number
            and first.job.attempt == expected_attempt
            and first.job.status in {JobStatus.FAILED, JobStatus.INTERRUPTED}
        ):
            request = first.job.request if materials is None else replace(first.job.request, materials=materials)
            return self.change_job(
                view, first.number, status=JobStatus.QUEUED, attempt=expected_attempt + 1, error=None, request=request,
            )
        return view

    def change_job(self, view, number, **changes):
        posts = list(view.posts)
        post = posts[number - 1]
        posts[number - 1] = replace(post, job=replace(post.job, **changes))
        view = replace(view, posts=tuple(posts))
        self.views[view.editor_id, view.id] = view
        return view


@pytest.fixture
def series_bot():
    telegram, store = Telegram(), SeriesStore()

    def restart():
        telegram.dispatcher = telegram.new_dispatcher(
            lambda service, editors: build_router(service, editors, series_service=store)
        )

    restart()
    return telegram, store, restart


async def _start(telegram, rules="/skip"):
    for message in ("/newseries", "Технологии", "Редакторы", rules, "120-400"):
        await telegram.message(message)


async def _submit(telegram, store):
    await _start(telegram)
    await telegram.message(PLAN_TEXT)
    await telegram.click(telegram.button("Подтвердить серию"))
    return next(iter(store.views.values()))


async def _open(telegram):
    await telegram.message("/series")
    await telegram.click(telegram.button("Открыть серию 1"))


def _last_text(telegram):
    return telegram.session.messages[-1].text


async def test_series_preview_validates_positions_and_confirms_once_across_restart(series_bot):
    telegram, store, restart = series_bot

    await telegram.message("/help")
    assert "/newseries" in _last_text(telegram) and "/series" in _last_text(telegram)
    await _start(telegram, "Пишем на русском <только текст>.")
    await telegram.message(PLAN_TEXT.replace("2 | Тема 1 | Ракурс 2", "2 | Тема 1 | РАКУРС 1"))
    assert "разные ракурсы" in _last_text(telegram)
    await telegram.message(PLAN_TEXT)
    summary = _last_text(telegram)
    assert all(text in summary for text in ("Технологии", "Редакторы", "Пишем на русском", "Ракурс 10", "Вклад 10"))
    callback = telegram.button("Подтвердить серию")
    assert store.views == {}
    await telegram.click(callback)
    restart()
    await telegram.click(callback)

    assert len(store.submissions) == 1
    plan = next(iter(store.plans.values()))
    assert (plan.min_chars, plan.max_chars) == (120, 400)
    assert plan.profile.rules == "Пишем на русском <только текст>."
    assert len(plan.posts) == 10
    assert "10. Тема 5" in _last_text(telegram)
    assert "Ожидает предыдущую" in _last_text(telegram)


async def test_initial_materials_are_saved_only_for_selected_post_after_preview(series_bot):
    telegram, store, _ = series_bot

    await _start(telegram)
    await telegram.message(PLAN_TEXT)
    old_confirmation = telegram.button("Подтвердить серию")
    await telegram.message("/materials 6")
    await telegram.message("/facts")
    assert "хотя бы один" in _last_text(telegram)
    source_text = "  Сохранить <текст> целиком\n  "
    await telegram.message("/source 1 | Документ | https://example.test/a\n" + source_text)
    await telegram.message("/facts")
    await telegram.message("/fact 1 1\nПодтвердить дату")
    await telegram.message("/done")
    assert "Фрагментов 1" in _last_text(telegram)
    await telegram.click(old_confirmation)
    assert store.views == {}
    await telegram.click(telegram.button("Подтвердить серию"))

    plan = next(iter(store.plans.values()))
    materials = plan.posts[5].materials
    assert materials.fragments[0].text == source_text
    assert materials.fragments[0].origin == "https://example.test/a"
    assert materials.facts[0].source_number == 1
    assert all(post.materials is None for post in (*plan.posts[:5], *plan.posts[6:]))


async def test_private_owner_can_open_ready_text_and_failure_report(series_bot):
    telegram, store, _ = series_bot
    view = await _submit(telegram, store)
    materials = MaterialSet(
        fragments=(SourceFragment(number=1, label="Описание", text="Тест", origin="https://example.test"),),
        facts=(RequiredFact(number=1, text="Дата встречи"),),
    )
    report = GroundingReport(claims=(), facts=(
        FactFinding(number=1, status=FindingStatus.MISSING, evidence=(), question="Когда встреча?"),
    ))
    view = store.change_job(view, 1, status=JobStatus.READY, draft_number=27, text="Готовый <текст>")
    view = store.change_job(
        view, 2, status=JobStatus.FAILED, error="Не хватает сведений.", text="Неодобренный текст",
        request=replace(view.posts[1].job.request, materials=materials),
        grounding=(
            GroundingRound(
                candidate=GroundedCandidate(text="Неодобренный текст", evidence=(), questions=()),
                report=report,
                validated=True,
            ),
        ),
    )

    await _open(telegram)
    assert "7. Тема 4" in _last_text(telegram)
    assert "Не хватает сведений." in _last_text(telegram)
    open_series = telegram.button("Открыть серию 1")
    open_ready = telegram.button("Открыть 1")
    open_failed = telegram.button("Открыть 2")
    before = len(telegram.session.messages)
    await telegram.click(open_ready, editor_id=3)
    await telegram.click(open_ready, chat_type="supergroup")
    assert len(telegram.session.messages) == before
    await telegram.message("/series", editor_id=2)
    assert "Технологии" not in _last_text(telegram)
    for callback in (open_series, open_ready, open_failed, telegram.button("Продолжить")):
        await telegram.click(callback, editor_id=2)
        assert "не найдена" in _last_text(telegram)

    await telegram.click(open_failed)
    assert "Когда встреча?" in _last_text(telegram)
    assert all("Неодобренный текст" not in message.text for message in telegram.session.messages)
    await telegram.click(telegram.button("Исходные материалы"))
    sent = telegram.session.messages[-1]
    assert "https://example.test" in sent.text
    assert sent.link_preview_options.is_disabled
    await telegram.click(open_ready)
    assert _last_text(telegram) == "Готовый <текст>"

    before = len(telegram.session.messages)
    await notify_result(telegram.bot, view.posts[0].job)
    messages = telegram.session.messages[before:]
    assert len(messages) == 1
    assert "№1" in messages[0].text and "Готовый <текст>" not in messages[0].text
    assert messages[0].reply_markup.inline_keyboard


@pytest.mark.parametrize("status", (JobStatus.FAILED, JobStatus.INTERRUPTED))
async def test_retry_and_correction_are_bound_to_failed_position_and_attempt(series_bot, status):
    telegram, store, _ = series_bot
    view = await _submit(telegram, store)
    view = store.change_job(view, 1, status=JobStatus.READY, draft_number=4, text="Готовый текст")
    view = store.change_job(view, 2, status=status, attempt=3)
    await _open(telegram)
    stale_resume = telegram.button("Продолжить")
    stale_correction = telegram.button("Уточнить материалы")

    await telegram.click(stale_resume)
    current = await store.get_series(1, view.id)
    assert current.posts[1].job.attempt == 4
    current = store.change_job(current, 2, status=JobStatus.FAILED)
    await telegram.click(stale_resume)
    await telegram.click(stale_correction)
    assert (await store.get_series(1, view.id)).posts[1].job.attempt == 4
    assert telegram.button("Уточнить материалы") != stale_correction
    await telegram.click(telegram.button("Уточнить материалы"))
    await telegram.message("/source 1 | Новые материалы\nДата встречи 1 ноября.")
    await telegram.message("/facts")
    await telegram.message("/done")
    save = telegram.button("Сохранить материалы и продолжить")
    assert (await store.get_series(1, view.id)).posts[1].job.request.materials is None
    await telegram.click(save)
    current = await store.get_series(1, view.id)
    assert current.posts[1].job.attempt == 5
    assert current.posts[1].job.request.materials.fragments[0].text == "Дата встречи 1 ноября."
    store.change_job(current, 2, status=JobStatus.FAILED)
    await telegram.click(save)
    assert (await store.get_series(1, view.id)).posts[1].job.attempt == 5
    assert current.posts[0].job.text == "Готовый текст"
    assert current.posts[2].job.attempt == 1


async def test_independent_draft_callbacks_cannot_retry_or_revise_series_child(series_bot):
    telegram, store, _ = series_bot
    view = await _submit(telegram, store)
    job = store.change_job(view, 1, status=JobStatus.FAILED).posts[0].job
    telegram.repository.jobs[1, job.id] = job
    await telegram.message("/drafts")
    assert "Повторить" not in [
        button.text
        for row in telegram.session.messages[-1].reply_markup.inline_keyboard
        for button in row
    ]
    await telegram.click(RetryDraft(request_id=job.id, attempt=job.attempt).pack())
    assert "/series" in _last_text(telegram)
    await telegram.click(ReviseMaterials(request_id=job.id).pack())
    assert "/series" in _last_text(telegram)
    assert telegram.repository.jobs[1, job.id] == job


async def test_repeated_material_button_preserves_series_materials_and_current_step(series_bot):
    telegram, store, _ = series_bot
    view = await _submit(telegram, store)
    store.change_job(view, 1, status=JobStatus.FAILED)
    await _open(telegram)
    revise = telegram.button("Уточнить материалы")

    await telegram.click(revise)
    await telegram.message("/source 1 | Объявление\nДата встречи 1 ноября.")
    await telegram.message("/facts")
    await telegram.message("/fact 1 1\nДата встречи")
    await telegram.click(revise)
    assert "/cancel" in _last_text(telegram)
    await telegram.message("/done")
    await telegram.click(telegram.button("Сохранить материалы и продолжить"))

    result = await store.get_series(1, view.id)
    assert result.posts[0].job.attempt == 2
    materials = result.posts[0].job.request.materials
    assert materials.fragments[0].text == "Дата встречи 1 ноября."
    assert materials.facts[0].text == "Дата встречи"


@pytest.mark.parametrize("old_form", ("series", "standalone"))
async def test_old_material_button_preserves_another_series_form(series_bot, old_form):
    telegram, store, _ = series_bot
    if old_form == "series":
        saved = await _submit(telegram, store)
        store.change_job(saved, 1, status=JobStatus.FAILED)
        await _open(telegram)
    else:
        materials = MaterialSet(fragments=(SourceFragment(number=1, label="Описание", text="Текст"),))
        job = DraftJob(
            uuid4(), 1, DraftRequest("Отдельный пост", "Читатели", 100, 200, materials=materials),
            1, JobStatus.READY, draft_number=1, text="Готовый текст",
        )
        telegram.repository.jobs[1, job.id] = job
        await notify_result(telegram.bot, job)
    old_revision = telegram.button("Уточнить материалы")

    await _start(telegram)
    await telegram.message(PLAN_TEXT)
    await telegram.message("/materials 6")
    await telegram.message("/source 1 | Объявление\nДата встречи 2 ноября.")
    await telegram.message("/facts")
    await telegram.click(old_revision)
    assert "/cancel" in _last_text(telegram)
    await telegram.message("/done")
    await telegram.click(telegram.button("Подтвердить серию"))

    new_plan = next(reversed(store.plans.values()))
    assert new_plan.posts[5].materials.fragments[0].text == "Дата встречи 2 ноября."


async def test_cancelled_series_cannot_be_submitted_or_change_active_draft_form(series_bot):
    telegram, store, _ = series_bot

    await _start(telegram)
    await telegram.message(PLAN_TEXT)
    confirmation = telegram.button("Подтвердить серию")
    await telegram.message("/cancel")
    assert "/newseries" in _last_text(telegram)
    await telegram.message("/newpost")
    await telegram.click(confirmation)
    assert store.views == {}
    for value in ("Обычный пост", "Читатели", "30-400"):
        await telegram.message(value)
    await telegram.click(telegram.button("Подтвердить"))
    assert len(telegram.repository.jobs) == 1


async def test_preview_fits_telegram_with_emoji_and_allocates_short_callbacks(series_bot):
    telegram, _, _ = series_bot

    await _start(telegram, "😀" * 2048)
    await telegram.message(PLAN_TEXT.replace("Вклад", "😀" * 100 + " вклад"))
    assert "10. Тема 5" in "\n".join(m.text for m in telegram.session.messages)
    last_markup = telegram.session.messages[-1].reply_markup
    assert last_markup is not None
    assert last_markup.inline_keyboard[0][0].text == "Подтвердить серию"
    for message in telegram.session.messages:
        assert len(message.text.encode("utf-16-le")) // 2 <= 4096
        if message.reply_markup:
            assert all(
                len(button.callback_data.encode()) <= 64
                for row in message.reply_markup.inline_keyboard
                for button in row
            )
