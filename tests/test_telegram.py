from dataclasses import replace
from itertools import count
from uuid import UUID, uuid4

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import AnswerCallbackQuery, SendMessage
from aiogram.types import Update

from src.application.drafts import DraftService
from src.application.models import DraftJob, DraftRequest, JobStatus


class RecordingSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.messages = []
        self.callbacks = []
        self.expire_callbacks = False

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):
        raise AssertionError('Telegram downloads are unexpected')
        yield b''

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, SendMessage):
            self.messages.append(method)
            return Update.model_validate({
                'update_id': 1,
                'message': message_data(len(self.messages), method.text, method.chat_id),
            }).message
        if isinstance(method, AnswerCallbackQuery):
            self.callbacks.append(method)
            if self.expire_callbacks:
                raise TelegramBadRequest(method, "query is too old")
            return True
        raise AssertionError(f'Unexpected Telegram request: {type(method).__name__}')


class InMemoryDraftRepository:
    def __init__(self):
        self.jobs = {}
        self.submit_calls = 0
        self.fail_submit = False

    async def submit(self, request_id, editor_id, request):
        self.submit_calls += 1
        if self.fail_submit:
            raise RuntimeError('private database details')
        return self.jobs.setdefault(
            (editor_id, request_id), DraftJob(request_id, editor_id, request, 1, JobStatus.QUEUED)
        )

    async def get(self, editor_id, request_id):
        return self.jobs.get((editor_id, request_id))

    async def list_recent(self, editor_id):
        return [job for (owner, _), job in self.jobs.items() if owner == editor_id]

    async def retry(self, editor_id, request_id):
        job = await self.get(editor_id, request_id)
        if job is not None and job.status in {JobStatus.FAILED, JobStatus.INTERRUPTED}:
            job = replace(job, status=JobStatus.QUEUED, attempt=job.attempt + 1, error=None)
            self.jobs[editor_id, request_id] = job
        return job


def user_data(editor_id):
    return {'id': editor_id, 'is_bot': False, 'first_name': 'Редактор'}


def message_data(message_id, text, editor_id, chat_type='private'):
    return {
        'message_id': message_id,
        'date': 1_700_000_000,
        'chat': {'id': editor_id if chat_type == 'private' else -100, 'type': chat_type},
        'from': user_data(editor_id),
        'text': text,
    }


class Telegram:
    def __init__(self):
        from src.bot.telegram import build_router

        self.session = RecordingSession()
        self.bot = Bot('42:test-token', session=self.session, default=DefaultBotProperties(parse_mode='HTML'))
        self.repository = InMemoryDraftRepository()
        self.service = DraftService(self.repository)
        self.update_ids = count(1)
        self.dispatcher = self.new_dispatcher(build_router)

    def new_dispatcher(self, build_router):
        dispatcher = Dispatcher()
        dispatcher.include_router(build_router(self.service, frozenset({1, 2})))
        return dispatcher

    async def message(self, text, editor_id=1, chat_type='private'):
        update_id = next(self.update_ids)
        update = Update.model_validate({
            'update_id': update_id,
            'message': message_data(update_id, text, editor_id, chat_type),
        })
        await self.dispatcher.feed_update(self.bot, update)

    async def click(self, data, editor_id=1, chat_type='private'):
        update_id = next(self.update_ids)
        update = Update.model_validate({
            'update_id': update_id,
            'callback_query': {
                'id': str(update_id),
                'from': user_data(editor_id),
                'chat_instance': 'test-chat',
                'message': message_data(1, 'Сообщение бота', editor_id, chat_type),
                'data': data,
            },
        })
        await self.dispatcher.feed_update(self.bot, update)

    def button(self, label):
        for method in reversed(self.session.messages):
            if method.reply_markup is None:
                continue
            for row in method.reply_markup.inline_keyboard:
                for button in row:
                    if label in button.text:
                        return button.callback_data
        raise AssertionError(f'Button not found: {label}')

    async def fill_form(self, topic='Тест <тема>', audience='Читатели'):
        for text in ('/newpost', topic, audience, '100-200'):
            await self.message(text)
        return self.button('Подтвердить')


@pytest.fixture
def telegram():
    return Telegram()


async def test_confirmation_saves_one_job_and_reports_saved_status_after_restart(telegram):
    from src.bot.telegram import build_router

    await telegram.message('/start')
    assert '/newpost' in telegram.session.messages[-1].text
    callback = await telegram.fill_form('  Тест <тема>  ')
    summary = telegram.session.messages[-1]
    assert 'Тест <тема>' in summary.text
    assert 'Читатели' in summary.text
    assert '100' in summary.text and '200' in summary.text
    assert summary.parse_mode is None
    assert telegram.repository.jobs == {}

    await telegram.click(callback)
    job = next(iter(telegram.repository.jobs.values()))
    assert job.request == DraftRequest('Тест <тема>', 'Читатели', 100, 200)
    assert UUID(callback.split(":")[1]) == job.id
    telegram.repository.jobs[1, job.id] = replace(job, status=JobStatus.RUNNING)
    telegram.dispatcher = telegram.new_dispatcher(build_router)
    await telegram.click(callback)
    assert 'готовится' in telegram.session.messages[-1].text.lower()
    assert telegram.repository.submit_calls == 1
    assert len(telegram.session.callbacks) == 2


async def test_stale_and_cancelled_confirmations_cannot_submit(telegram):
    first = await telegram.fill_form('Первая тема')
    second = await telegram.fill_form('Вторая тема')
    assert first != second
    await telegram.click(first)
    assert telegram.repository.jobs == {}
    await telegram.click(second)
    assert [job.request.topic for job in telegram.repository.jobs.values()] == ['Вторая тема']

    cancelled = await telegram.fill_form('Отменённая тема')
    await telegram.message('/cancel')
    await telegram.click(cancelled)
    assert len(telegram.repository.jobs) == 1


async def test_invalid_form_fields_can_be_corrected_in_place(telegram):
    await telegram.message('/newpost')
    await telegram.message(' ')
    assert 'тему' in telegram.session.messages[-1].text.lower()
    await telegram.message('Тема')
    await telegram.message('Читатели')
    for invalid_range in ('0-200', '200-100', '100-4097', 'сто-двести'):
        await telegram.message(invalid_range)
        assert '4096' in telegram.session.messages[-1].text
        assert telegram.session.messages[-1].reply_markup is None
    await telegram.message(' 1 – 4096 ')
    await telegram.click(telegram.button('Подтвердить'))
    job = next(iter(telegram.repository.jobs.values()))
    assert job.request == DraftRequest('Тема', 'Читатели', 1, 4096)


async def test_messages_and_callbacks_are_restricted_to_private_allowed_editors(telegram):
    callback = await telegram.fill_form()
    count_before = len(telegram.session.messages)
    for editor_id, chat_type in ((3, 'private'), (1, 'supergroup')):
        await telegram.message('/newpost', editor_id, chat_type)
        await telegram.click(callback, editor_id, chat_type)
    assert len(telegram.session.messages) == count_before
    assert telegram.session.callbacks == []

    await telegram.click(callback, editor_id=2)
    assert telegram.repository.jobs == {}
    await telegram.click(callback)
    assert len(telegram.repository.jobs) == 1
    await telegram.message('/drafts', editor_id=1)
    open_callback = telegram.button('Открыть')
    await telegram.message('/drafts', editor_id=2)
    assert 'Тест <тема>' not in telegram.session.messages[-1].text
    await telegram.click(open_callback, editor_id=2)
    assert 'Тест <тема>' not in telegram.session.messages[-1].text
    assert telegram.session.messages[-1].chat_id == 2


@pytest.mark.parametrize('status', (JobStatus.FAILED, JobStatus.INTERRUPTED))
async def test_drafts_reopens_failure_and_retry_requires_current_explicit_click(telegram, status):
    job = DraftJob(uuid4(), 1, DraftRequest('Тема', 'Читатели', 100, 200), 1, status,
                   error='Модель вернула пустой текст.' if status == JobStatus.FAILED else None)
    telegram.repository.jobs[1, job.id] = job
    await telegram.message('/drafts')
    await telegram.click(telegram.button('Открыть'))
    if job.error:
        assert job.error in telegram.session.messages[-1].text
    old_retry = telegram.button('Повторить')
    assert telegram.repository.jobs[1, job.id].attempt == 1

    await telegram.click(old_retry)
    retried = telegram.repository.jobs[1, job.id]
    assert retried.attempt == 2
    assert retried.status == JobStatus.QUEUED
    telegram.repository.jobs[1, job.id] = replace(retried, status=JobStatus.FAILED)
    await telegram.click(old_retry)
    assert telegram.repository.jobs[1, job.id].attempt == 2


async def test_temporary_error_does_not_expose_details_or_discard_pending_form(telegram):
    callback = await telegram.fill_form()
    telegram.repository.fail_submit = True
    await telegram.click(callback)
    assert 'private database details' not in telegram.session.messages[-1].text
    assert telegram.repository.jobs == {}
    telegram.repository.fail_submit = False
    await telegram.click(callback)
    assert len(telegram.repository.jobs) == 1


async def test_notification_and_reopening_send_max_length_draft_as_raw_text(telegram):
    from src.bot.telegram import notify_result

    text = '<тег>😀' + 'я' * 4090
    job = DraftJob(uuid4(), 1, DraftRequest('Тема', 'Читатели', 1, 4096), 1,
                   JobStatus.READY, draft_number=27, text=text)
    telegram.repository.jobs[1, job.id] = job
    await notify_result(telegram.bot, job)
    assert telegram.session.messages[-1].text == text
    assert telegram.session.messages[-1].chat_id == 1
    assert telegram.session.messages[-1].parse_mode is None
    assert any('27' in method.text for method in telegram.session.messages[:-1])

    await telegram.message('/drafts')
    await telegram.click(telegram.button('Открыть'))
    assert telegram.session.messages[-1].text == text
    assert telegram.session.messages[-1].parse_mode is None


async def test_long_form_previews_fit_telegram_and_preserve_full_input(telegram):
    topic, audience = '😀' * 4096, 'я' * 4096
    callback = await telegram.fill_form(topic, audience)
    summary = telegram.session.messages[-1].text
    assert len(summary) <= 4096
    assert 'сокращ' in summary.lower()
    await telegram.click(callback)
    job = next(iter(telegram.repository.jobs.values()))
    assert job.request.topic == topic
    assert job.request.audience == audience
    await telegram.message('/drafts')
    assert len(telegram.session.messages[-1].text) <= 4096


@pytest.mark.parametrize("action", ("confirm", "open", "retry"))
async def test_expired_callback_answer_does_not_cancel_action(telegram, action):
    if action == "confirm":
        callback = await telegram.fill_form()
    else:
        job = DraftJob(uuid4(), 1, DraftRequest("Тема", "Читатели", 100, 200), 1,
                       JobStatus.FAILED, error="Модель вернула пустой текст.")
        telegram.repository.jobs[1, job.id] = job
        await telegram.message("/drafts")
        callback = telegram.button("Открыть" if action == "open" else "Повторить")

    telegram.session.expire_callbacks = True
    await telegram.click(callback)

    job = next(iter(telegram.repository.jobs.values()))
    if action == "open":
        assert job.attempt == 1
        assert job.error in telegram.session.messages[-1].text
    else:
        assert job.attempt == (1 if action == "confirm" else 2)
        assert job.status == JobStatus.QUEUED
        assert "очереди" in telegram.session.messages[-1].text


@pytest.mark.parametrize("field", ("topic", "audience"))
async def test_invalid_symbol_can_be_corrected_in_the_current_field(telegram, field):
    await telegram.message("/newpost")
    if field == "topic":
        await telegram.message("Те\x00ма")
        assert "недопустимый символ" in telegram.session.messages[-1].text
    await telegram.message("Тема")
    if field == "audience":
        await telegram.message("Чита\x00тели")
        assert "недопустимый символ" in telegram.session.messages[-1].text
    await telegram.message("Читатели")
    await telegram.message("100-200")
    await telegram.click(telegram.button("Подтвердить"))
    job = next(iter(telegram.repository.jobs.values()))
    assert job.request == DraftRequest("Тема", "Читатели", 100, 200)
