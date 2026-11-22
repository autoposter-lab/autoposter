import json
from datetime import datetime, timezone
from functools import partial
from itertools import count

import httpx
from aiogram import Bot, Dispatcher
from aiogram.methods import SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from openai import AsyncOpenAI

from src.application.drafts import DraftService, DraftWorker
from src.application.models import JobStatus
from src.bot.telegram import build_router, notify_result
from src.integrations.llm.openai import PROMPT_VERSION, OpenAIDraftGenerator


async def test_editor_gets_saved_draft_and_can_reopen_it_after_restart(repository, monkeypatch):
    draft_repository, _ = repository
    editor = User(id=456, is_bot=False, first_name="Редактор")
    chat = Chat(id=editor.id, type="private")
    message_ids = count(1)
    telegram_calls = []
    model_calls = []
    draft_text = "В городском саду удобно выращивать мяту."

    def make_dispatcher():
        dispatcher = Dispatcher()
        dispatcher.include_router(build_router(DraftService(draft_repository), frozenset({editor.id})))
        return dispatcher

    def message(text: str):
        return Message(
            message_id=next(message_ids),
            date=datetime.now(timezone.utc),
            chat=chat,
            from_user=editor,
            text=text,
        )

    async def record_telegram_call(bot, method, timeout=None):
        telegram_calls.append(method)
        return True

    async def model_response(request: httpx.Request) -> httpx.Response:
        model_calls.append(json.loads(request.content))
        return httpx.Response(200, json={
            "id": "resp_test",
            "object": "response",
            "created_at": 1,
            "model": "pilot-model",
            "status": "completed",
            "output": [{
                "type": "message",
                "id": "msg_test",
                "status": "completed",
                "role": "assistant",
                "content": [{"type": "output_text", "text": json.dumps({"text": draft_text}), "annotations": []}],
            }],
        })

    def last_button():
        sent = next(method for method in reversed(telegram_calls) if isinstance(method, SendMessage))
        return sent.reply_markup.inline_keyboard[0][0].callback_data

    async def send(dispatcher, bot, text):
        await dispatcher.feed_update(bot, Update(update_id=next(message_ids), message=message(text)))

    async def click(dispatcher, bot, callback, text):
        update_id = next(message_ids)
        await dispatcher.feed_update(bot, Update(
            update_id=update_id,
            callback_query=CallbackQuery(
                id=str(update_id),
                from_user=editor,
                chat_instance="test-chat",
                data=callback,
                message=message(text),
            ),
        ))

    bot = Bot("987654:TEST_TOKEN")
    monkeypatch.setattr(bot.session, "make_request", record_telegram_call)
    async with bot, AsyncOpenAI(
        api_key="test-key",
        base_url="https://openai.test/v1",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(model_response), trust_env=False),
    ) as client:
        dispatcher = make_dispatcher()
        for value in ("/newpost", "Городские сады", "Начинающие садоводы", "20-80"):
            await send(dispatcher, bot, value)

        confirmation = last_button()
        await click(dispatcher, bot, confirmation, "Подтвердите задание")
        await click(dispatcher, bot, confirmation, "Подтвердите задание")
        jobs = await draft_repository.list_recent(editor.id)
        assert len(jobs) == 1
        assert jobs[0].status == JobStatus.QUEUED
        assert model_calls == []

        worker = DraftWorker(
            draft_repository,
            OpenAIDraftGenerator(client, "pilot-model"),
            partial(notify_result, bot),
            prompt_version=PROMPT_VERSION,
            model_name="pilot-model",
        )
        assert await worker.run_once()
        assert not await worker.run_once()

        assert len(model_calls) == 1
        assert model_calls[0]["store"] is False
        saved = await draft_repository.get(editor.id, jobs[0].id)
        assert saved.status == JobStatus.READY
        assert saved.text == draft_text
        assert any(isinstance(method, SendMessage) and method.text == draft_text for method in telegram_calls)

        restarted = make_dispatcher()
        telegram_calls.clear()
        await send(restarted, bot, "/drafts")
        await click(restarted, bot, last_button(), "Последние задания")
        assert any(isinstance(method, SendMessage) and method.text == draft_text for method in telegram_calls)
