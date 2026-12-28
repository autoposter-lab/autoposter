import json
from unittest.mock import AsyncMock

import httpx2
import pytest
import test_agent
from test_agent import response, tool
from test_chat import event

from src.agent.history import History
from src.cards import paragraph, save
from src.chat import receive
from src.config import settings
from src.db import one, rows, run
from src.jobs import process

api = test_agent.api


def compact():
    return httpx2.Response(
        200,
        json={
            "id": "cmp_1",
            "object": "response.compaction",
            "created_at": 1760000000,
            "output": [
                {"type": "compaction", "id": "cmp_1", "encrypted_content": "encrypted-summary"}
            ],
            "usage": {
                "input_tokens": 4000,
                "input_tokens_details": {"cached_tokens": 2048, "cache_write_tokens": 512},
                "output_tokens": 100,
                "total_tokens": 4100,
            },
        },
    )


async def test_history_preserves_prefix_and_omits_file_contents(api):
    generate, replies, requests, _calls = api
    load = AsyncMock(return_value=b"private material")
    materials = AsyncMock(return_value=[{"id": 7, "name": "a.txt", "mime": "text/plain"}])
    history = History()
    replies.extend(
        [
            response(tool("read_file", file_id=7)),
            response(tool("draft", blocks=["Первая версия"], text="Замечание")),
            response(tool("message", text="Да")),
        ]
    )
    kwargs = {"model": "gpt-6-luna", "materials": materials, "load_material": load}
    result = await generate("Пост по файлу", history=history, **kwargs)
    assert "private material" in str(requests[1]["input"])
    saved = History.load(history.dump(), False)
    await generate("Есть замечания?", history=saved, document=result.document, **kwargs)
    assert requests[0]["prompt_cache_options"] == {"mode": "implicit", "ttl": "30m"}
    assert "prompt_cache_breakpoint" in str(requests[0]["input"])
    assert requests[0]["tools"] == requests[-1]["tools"]
    prefix = requests[0]["input"]
    assert prefix == requests[-1]["input"][: len(prefix)]
    content = str(requests[-1]["input"])
    assert "private material" not in content
    assert content.count("a.txt") == 1
    assert content.count("Первая версия") == 1 and "Замечание" in content
    load.assert_awaited_once_with(7)


@pytest.mark.parametrize("changed", [True, False])
async def test_materials_sent_on_change_and_restored_after_compaction(api, changed):
    generate, replies, requests, _ = api
    history = History()
    files = [{"id": 7, "name": "a.txt", "mime": "text/plain"}]
    urls = ["https://example.org/article"]
    doc = paragraph("Текст поста")

    async def turn(text, compact_now=False):
        nonlocal history
        if compact_now:
            replies.append(compact())
        replies.append(response(tool("message", text="Да")))
        await generate(
            text,
            history=history,
            materials=AsyncMock(return_value=list(files)),
            urls=urls,
            document=doc,
            model="gpt-6-luna",
            compact_tokens=1 if compact_now else 200_000,
        )
        history = History.load(history.dump(), False)
        return requests[-1]["input"]

    await turn("Материалы получены?")
    repeated = await turn("Продолжим?")
    assert str(repeated).count("a.txt") == str(repeated).count(urls[0]) == 1
    assert json.loads(repeated[-1]["content"]) == {"task": "Продолжим?"}
    files.append({"id": 9, "name": "b.png", "mime": "image/png"})
    added = await turn("Видишь картинку?")
    task = json.loads(added[-1]["content"])
    assert task["images"] == files[1:] and task["documents"] == files[:1]
    if changed:
        urls.append("https://example.org/новая")
        history.document_changed = True
    for data in [await turn("Сожми", compact_now=True), await turn("Следующее задание")]:
        after = str(data)
        assert "encrypted-summary" in after
        for value in ["a.txt", "b.png", "Текст поста", *urls]:
            assert after.count(value) == 1


async def test_compaction_replays_summary_and_preserves_exact_draft(api):
    generate, replies, requests, calls = api
    history = History(document_changed=False, sources=["https://example.org"])
    history.append("Старое задание", "Старый ответ")
    replies.extend(
        [compact(), response(tool("message", text="Понял")), response(tool("message", text="Да"))]
    )
    doc = paragraph("Точный текст поста")
    await generate(
        "Новое задание", history=history, model="gpt-6-luna", compact_tokens=1, document=doc
    )
    assert [c[1] for c in calls] == ["compact", "text"]
    assert History.load(history.dump(), False).sources == ["https://example.org"]
    assert calls[0][2]["cache_read_tokens"] == 2048
    assert calls[0][2]["cache_write_tokens"] == 512
    assert "Старое задание" in str(requests[0]["input"])
    assert "Новое задание" not in str(requests[0]["input"])
    await generate(
        "Продолжаем?", history=History.load(history.dump(), False), model="gpt-6-luna", document=doc
    )
    for req in requests[1:]:
        data = str(req["input"])
        assert "encrypted-summary" in data
        assert "Старое задание" not in data
        assert "Новое задание" in data and "Точный текст поста" in data
        assert req["store"] is False


async def test_compaction_during_tool_call_restores_task_and_materials(api):
    generate, replies, requests, calls = api
    data = response(tool("read_file", file_id=7)).json()
    data["usage"]["input_tokens"] = 100_000
    replies.extend(
        [
            httpx2.Response(200, json=data),
            compact(),
            response(tool("message", text="Готово")),
        ]
    )
    await generate(
        "Сравни с отчётом",
        history=[("Предыдущий вопрос", "Ответ")],
        materials=AsyncMock(return_value=[{"id": 7, "name": "a.txt", "mime": "text/plain"}]),
        urls=["https://example.org/article"],
        document=paragraph("Итоги"),
        preview=None,
        compact_tokens=95_000,
        model="gpt-6-luna",
    )
    assert [kind for _, kind, _ in calls] == ["text", "compact", "text"]
    content = str(requests[-1]["input"])
    for text in ["Сравни с отчётом", "Итоги", "https://example.org/article", "encrypted-summary"]:
        assert content.count(text) == 1
    assert "abc" in content


@pytest.mark.parametrize("streaming", [False, True])
async def test_context_limit_error_without_history(api, streaming):
    generate, replies, _requests, calls = api
    replies.append(
        httpx2.Response(
            400,
            json={
                "error": {
                    "code": "context_length_exceeded",
                    "type": "invalid_request_error",
                    "message": "Context too long",
                }
            },
        )
    )
    with pytest.raises(ValueError, match="/new"):
        await generate("Текст", preview=(lambda _: None) if streaming else None)
    assert len(calls) == 1


async def test_saved_context_survives_restart_edit_and_failure(db, api, monkeypatch):
    _, replies, requests, _ = api
    bot = AsyncMock()
    bot.send_message.return_value.message_id = 15
    monkeypatch.setattr(settings, "api_key", "test")
    monkeypatch.setattr(settings, "admins", [1])
    monkeypatch.setattr(settings, "model", "gpt-6-luna")
    await receive(bot, event(1, "/start"))
    async with db.begin() as c:
        d = await one(c, "INSERT INTO dialogs(owner,thread) VALUES(1,7) RETURNING id")
        await run(
            c,
            "INSERT INTO jobs(dialog,prompt,answer,state) VALUES(:d,'Прежняя просьба','Старый ответ','done')",
            d=d.id,
        )

    async def turn(text, reply, thread=7):
        await receive(bot, event(1, text, thread))
        replies.append(reply)
        async with db.connect() as c:
            job = await one(c, "SELECT id FROM jobs WHERE state='queued'")
        await process(bot, job.id)

    await turn("Начало", response(tool("draft", blocks=["Версия агента"])))
    assert "Прежняя просьба" in str(requests[-1]["input"])
    await turn("Другая тема", response(tool("message", text="Тема 8")), thread=8)
    assert "Версия агента" not in str(requests[-1]["input"])
    async with db.begin() as c:
        current = await one(c, "SELECT * FROM dialogs WHERE thread=7")
        await save(c, current, current.version, paragraph("Правка из редактора"))
    await turn("Неудачная просьба", httpx2.Response(503))
    await turn("Следующая просьба", response(tool("message", text="Готово")))
    data = str(requests[-1]["input"])
    assert "Неудачная просьба" not in data and "Тема 8" not in data
    assert "Версия агента" in data and "Правка из редактора" in data
    await turn("Ещё", response(tool("message", text="Хорошо")))
    assert str(requests[-1]["input"]).count("Правка из редактора") == 1
    monkeypatch.setattr(settings, "compact_tokens", 1)
    replies.append(compact())
    await turn("Сожми", response(tool("message", text="Ответ")))
    async with db.connect() as c:
        saved = await one(c, "SELECT messages FROM dialog_contexts WHERE dialog=:d", d=d.id)
        assert b"encrypted-summary" in saved.messages
        assert (await one(c, "SELECT state FROM jobs WHERE prompt='Сожми'")).state == "done"
        assert (
            await one(c, "SELECT count(*) n FROM jobs WHERE dialog=:d AND state='done'", d=d.id)
        ).n == 5
        assert (
            await one(c, "SELECT cache_read_tokens FROM expenses WHERE kind='compact'")
        ).cache_read_tokens == 2048
    await receive(bot, event(1, "/reset"))
    key = bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
    await receive(bot, event(1, button=key))
    async with db.connect() as c:
        assert not await rows(c, "SELECT * FROM dialog_contexts")
        assert not await rows(
            c,
            "SELECT * FROM expenses WHERE cache_read_tokens IS NOT NULL OR cache_write_tokens IS NOT NULL",
        )


async def test_notification_timeout_keeps_completed_draft_and_card(db, api, monkeypatch):
    _, replies, requests, _ = api
    bot = AsyncMock()
    monkeypatch.setattr(settings, "api_key", "test")
    monkeypatch.setattr(settings, "admins", [1])
    await receive(bot, event(1, "/start"))
    await receive(bot, event(1, "Напиши пост и объясни выбор", 7))
    async with db.connect() as c:
        job = await one(c, "SELECT id FROM jobs")

    async def send(owner, text, **kwargs):
        if text == "Пояснение":
            raise TimeoutError
        # Карточку можно открыть в редакторе сразу после получения.
        async with db.connect() as c:
            row = await one(c, "SELECT document FROM dialogs WHERE thread=7")
            assert row.document == paragraph("Готовый текст")
        return AsyncMock(message_id=918)

    bot.send_message.side_effect = send
    replies.append(response(tool("draft", blocks=["Готовый текст"], text="Пояснение")))
    await process(bot, job.id)
    await process(bot, job.id)
    assert len(requests) == 1
    async with db.connect() as c:
        saved = await one(
            c,
            """SELECT d.card,j.state,j.answer,h.version
            FROM dialogs d JOIN jobs j ON j.dialog=d.id JOIN dialog_contexts h ON h.dialog=d.id
            WHERE j.id=:id""",
            id=job.id,
        )
        assert saved.state == "done" and saved.version == 1 and saved.card == 918
        assert saved.answer == "Готовый текст\nПояснение"


async def test_failed_answer_delivery_does_not_block_manual_input(db, api, monkeypatch):
    _, replies, _, _ = api
    bot = AsyncMock()
    monkeypatch.setattr(settings, "api_key", "test")
    monkeypatch.setattr(settings, "admins", [1])
    await receive(bot, event(1, "/start"))
    await receive(bot, event(1, "Что умеешь?", 7))
    async with db.connect() as c:
        job = await one(c, "SELECT id FROM jobs")
    bot.send_message.side_effect = TimeoutError
    replies.append(response(tool("message", text="Помогаю с постами.")))
    await process(bot, job.id)
    bot.send_message.side_effect = None
    bot.send_message.return_value.message_id = 123
    await receive(bot, event(1, "/post Свой текст", 7))
    async with db.connect() as c:
        assert (await one(c, "SELECT state FROM jobs")).state == "done"
        assert (await one(c, "SELECT document FROM dialogs WHERE thread=7")).document == paragraph(
            "Свой текст"
        )


@pytest.mark.parametrize("failure", ["budget", "provider"])
async def test_compaction_failure_does_not_replace_context(db, api, monkeypatch, failure):
    from src.usage import LIMIT

    _, replies, requests, _ = api
    bot = AsyncMock()
    monkeypatch.setattr(settings, "api_key", "test")
    monkeypatch.setattr(settings, "admins", [1])
    monkeypatch.setattr(settings, "model", "gpt-6-luna")
    monkeypatch.setattr(settings, "compact_tokens", 1)
    monkeypatch.setattr(settings, "prices", {"gpt-6-luna": (0.1, 0.5)})
    if failure == "budget":
        monkeypatch.setattr(settings, "limit", 0.00001)
    await receive(bot, event(1, "/start"))
    old = History()
    old.append("Просьба", "Ответ")
    async with db.begin() as c:
        d = await one(c, "INSERT INTO dialogs(owner,thread) VALUES(1,7) RETURNING id")
        await run(
            c,
            "INSERT INTO dialog_contexts VALUES(:d,'gpt-6-luna',0,:data)",
            d=d.id,
            data=old.dump(),
        )
    await receive(bot, event(1, "Продолжай", 7))
    async with db.connect() as c:
        item = await one(c, "SELECT id FROM jobs")
    replies.append(httpx2.Response(503) if failure == "provider" else compact())
    await process(bot, item.id)
    assert len(requests) == 1
    reply = bot.send_message.call_args.args[1]
    if failure == "budget":
        assert reply == LIMIT
    else:
        assert "недоступна" in reply
    async with db.connect() as c:
        assert (await one(c, "SELECT messages FROM dialog_contexts")).messages == old.dump()
        assert (await one(c, "SELECT state FROM jobs")).state == "failed"
        assert (await one(c, "SELECT kind FROM expenses")).kind == "compact"


async def test_harness_clears_old_results_without_losing_conversation(api):
    generate, replies, requests, calls = api
    history = History()
    history.append("Первый вопрос", "Первый ответ")
    materials = AsyncMock(return_value=[{"id": 7, "name": "a.txt", "mime": "text/plain"}])
    text = "".join(str(i) * 8000 for i in range(4))
    for i in range(4):
        call = tool("read_file", file_id=7, offset=i * 8000)
        data = response(call | {"call_id": f"call_{i}"}).json()
        data["usage"]["input_tokens"] = 100_000 if i == 3 else 10
        replies.append(httpx2.Response(200, json=data))
    replies.append(response(tool("message", text="Готово")))
    await generate(
        "Изучи текст",
        history=history,
        materials=materials,
        load_material=AsyncMock(return_value=text.encode()),
        preview=None,
        compact_tokens=95_000,
    )
    assert [c[1] for c in calls] == ["text"] * 5
    assert "0" * 8000 in str(requests[1]["input"])
    final = str(requests[-1]["input"])
    assert "0" * 8000 not in final
    assert "3" * 8000 in final
    saved = History.load(history.dump(), False)
    assert [message.parts[0].content for message in saved.messages[:2]] == [
        "Первый вопрос",
        "Первый ответ",
    ]
    assert saved.messages[-1].parts[0].content == "Готово"


async def test_model_switch_restores_recent_turns_without_old_summary(db, api, monkeypatch):
    _, replies, requests, _ = api
    bot = AsyncMock()
    monkeypatch.setattr(settings, "api_key", "test")
    monkeypatch.setattr(settings, "admins", [1])
    monkeypatch.setattr(settings, "compact_tokens", 20_000)
    monkeypatch.setattr(settings, "model", "gpt-6-luna")
    await receive(bot, event(1, "/start"))
    old = History(sources=["https://example.org/guide"])
    old.append("Прежняя модель", "Чужой формат резюме")
    async with db.begin() as c:
        d = await one(c, "INSERT INTO dialogs(owner,thread) VALUES(1,7) RETURNING id")
        await run(
            c, "INSERT INTO dialog_contexts VALUES(:d,'older',0,:data)", d=d.id, data=old.dump()
        )
        await run(
            c,
            """INSERT INTO jobs(dialog,prompt,answer,state) VALUES
            (:d,'Давний вопрос',repeat('x',21000),'done'),(:d,'Последний вопрос','Вчера','done')""",
            d=d.id,
        )
    await receive(bot, event(1, "Продолжай", 7))
    async with db.connect() as c:
        item = await one(c, "SELECT id FROM jobs WHERE state='queued'")
    replies.append(response(tool("message", text="Хорошо")))
    await process(bot, item.id)
    content = str(requests[-1]["input"])
    assert "Давний вопрос" not in content and "Чужой формат" not in content
    assert "Последний вопрос" in content and "Вчера" in content
    async with db.connect() as c:
        saved = await one(c, "SELECT messages FROM dialog_contexts")
        assert History.load(saved.messages, False).sources == old.sources
        assert (await one(c, "SELECT count(*) n FROM jobs")).n == 3
