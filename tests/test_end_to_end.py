import json
from datetime import datetime, timezone
from functools import partial
from itertools import count

import httpx
import pytest
from aiogram import Bot, Dispatcher
from aiogram.methods import SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from openai import AsyncOpenAI

from src.application.drafts import DraftService, DraftWorker
from src.application.grounding_models import FindingStatus
from src.application.models import JobStatus
from src.bot.telegram import build_router, notify_result
from src.integrations.llm.grounded import OpenAIGrounding
from src.integrations.llm.openai import PROMPT_VERSION, OpenAIDraftGenerator


@pytest.mark.parametrize("scenario", ["free", "grounded", "missing"])
async def test_editor_can_reopen_saved_result_after_restart(repository, monkeypatch, scenario):
    grounded = scenario != "free"
    missing = scenario == "missing"
    draft_repository, _ = repository
    editor = User(id=456, is_bot=False, first_name="Редактор")
    chat = Chat(id=editor.id, type="private")
    message_ids = count(1)
    telegram_calls = []
    model_calls = []
    draft_text = "В городском саду удобно выращивать мяту."
    fragment_text = "Для городского сада подходит мята." if not missing else "Сад находится в городе."
    question = "Какое растение подходит для городского сада?"
    evidence = [] if missing else [{"source_number": 1, "quote": "подходит мята"}]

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
        result = {"text": draft_text}
        if grounded and len(model_calls) == 1:
            result.update(evidence=evidence, questions=[question] if missing else [])
        elif grounded:
            result = {
                "claims": [{
                    "claim": draft_text,
                    "status": "unsupported" if missing else "supported",
                    "evidence": evidence,
                    "question": None,
                }],
                "facts": [{
                    "number": 1,
                    "status": "missing" if missing else "supported",
                    "evidence": evidence,
                    "question": question if missing else None,
                }],
            }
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
                "content": [{"type": "output_text", "text": json.dumps(result), "annotations": []}],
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
        command = "/grounded" if grounded else "/newpost"
        for value in (command, "Городские сады", "Начинающие садоводы", "20-80"):
            await send(dispatcher, bot, value)

        if grounded:
            for value in (
                f"/source 1 | Справочник | https://example.test/garden\n{fragment_text}",
                "/facts", "/fact 1 1\nПодходящее растение", "/done",
            ):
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
            grounding=OpenAIGrounding(client, "pilot-model"),
        )
        assert await worker.run_once()
        assert not await worker.run_once()

        assert len(model_calls) == (2 if grounded else 1)
        assert all(call["store"] is False for call in model_calls)
        saved = await draft_repository.get(editor.id, jobs[0].id)
        assert saved is not None
        assert saved.status == (JobStatus.FAILED if missing else JobStatus.READY)
        assert saved.text == (None if missing else draft_text)
        if grounded:
            assert saved.request.materials.fragments[0].text == fragment_text
            check = saved.grounding[0]
            assert check.validated
            assert check.report.facts[0].status == (FindingStatus.MISSING if missing else FindingStatus.SUPPORTED)

        def assert_messages():
            texts = [method.text for method in telegram_calls if isinstance(method, SendMessage)]
            assert (draft_text in texts) is not missing
            if grounded:
                assert any(
                    text != draft_text and (question if missing else "подходит мята") in text
                    for text in texts
                )

        assert_messages()

        restarted = make_dispatcher()
        telegram_calls.clear()
        await send(restarted, bot, "/drafts")
        await click(restarted, bot, last_button(), "Последние задания")
        assert_messages()
