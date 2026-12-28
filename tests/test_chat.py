import asyncio
from itertools import count
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import AiogramError
from aiogram.types import Update
from fastapi.testclient import TestClient

from src.chat import receive
from src.config import settings
from src.db import one
from src.main import app

ids = count(1)


def event(owner, text="", thread=0, button="", **fields):
    ident = next(ids)
    sender = {"id": owner, "first_name": "Автор", "is_bot": False}
    message = {
        "message_id": ident,
        "date": 1770000000,
        "chat": {"type": "private", "id": owner},
        "from": sender,
        "message_thread_id": thread,
        "text": text,
        **fields,
    }
    if button:
        return Update.model_validate(
            {
                "update_id": ident,
                "callback_query": {
                    "id": str(ident),
                    "from": sender,
                    "message": message,
                    "data": button,
                    "chat_instance": "test",
                },
            }
        )
    return Update.model_validate({"update_id": ident, "message": message})


def test_fake():
    assert TestClient(app).post("/telegram", json={}).status_code == 403


async def test_grant(db, monkeypatch):
    bot = AsyncMock()
    monkeypatch.setattr(settings, "admins", [1])
    msg = event(2, "/start")
    await receive(bot, msg)
    await receive(bot, msg)
    await receive(bot, event(1, "/grant_access", chat={"id": 1, "type": "group"}))
    bot.send_message.assert_awaited_once_with(2, "Нет доступа")
    for _ in range(2):
        await receive(bot, event(1, "/grant_access"))
        key = bot.send_message.call_args.kwargs["reply_markup"].keyboard[0][0]
        request = key.request_users.request_id
        await receive(
            bot, event(1, users_shared={"request_id": request, "users": [{"user_id": 2}]})
        )
        await receive(bot, event(1, button=f"access:{request}"))
    await receive(bot, event(2, "/grant_access"))
    assert bot.send_message.call_args.args == (2, "Нет доступа")
    async with db.connect() as c:
        assert (await one(c, "SELECT count(*) n FROM users"))["n"] == 2


async def test_consent(db, monkeypatch):
    bot = AsyncMock()
    monkeypatch.setattr(settings, "admins", [1])
    await receive(bot, event(1, "Задание"))
    assert "OpenAI" in bot.send_message.call_args.args[1]
    await receive(bot, event(1, "/start"))
    assert "О чём" in bot.send_message.call_args.args[1]
    await receive(bot, event(1, "/help"))
    assert "/new" in bot.send_message.call_args.args[1]


async def test_topics(db, monkeypatch):
    from types import SimpleNamespace

    bot = AsyncMock()
    monkeypatch.setattr(settings, "admins", [1])
    await receive(bot, event(1, "/start"))
    bot.create_forum_topic.side_effect = [SimpleNamespace(message_thread_id=i) for i in [3, 4]] + [
        TimeoutError()
    ]
    for thread in (3, 4):
        await receive(bot, event(1, "/new"))
        assert bot.send_message.call_args.kwargs["message_thread_id"] == thread
    await receive(bot, event(1, "/new"))
    assert "Не удалось" in bot.send_message.call_args.args[1]


async def test_jobs(db, monkeypatch):
    from src import agent
    from src.cards import paragraph
    from src.db import rows
    from src.jobs import process

    bot = AsyncMock()
    bot.send_message.return_value.message_id = 15
    monkeypatch.setattr(settings, "admins", [1])
    await receive(bot, event(1, "/start"))
    for text, thread in [("Начало", 2), ("Вывод", 2), ("Вопрос", 3)]:
        await receive(bot, event(1, text, thread))
    async with db.connect() as c:
        jobs = await rows(c, "SELECT * FROM jobs ORDER BY id")
    mock = AsyncMock(
        side_effect=[
            agent.Message(text="Ответ"),
            agent.Draft(paragraph("А"), ""),
            agent.Draft(paragraph("Б"), ""),
        ]
    )
    monkeypatch.setattr(agent, "generate", mock)
    for i in [2, 0, 1]:
        await process(bot, jobs[i]["id"])
    assert mock.await_args_list[1].kwargs["history"].messages == []
    history = mock.await_args_list[2].kwargs["history"].messages
    assert [m.parts[0].content for m in history] == ["Начало", "А"]
    assert mock.await_args_list[2].kwargs["document"] == paragraph("А")
    assert bot.edit_message_text.call_args.args[0] == "Б"


@pytest.mark.parametrize("unsupported", [False, True])
async def test_progress_until_final_answer(db, monkeypatch, unsupported):
    from src import agent
    from src.jobs import process

    bot = AsyncMock()
    monkeypatch.setattr(settings, "admins", [1])
    await receive(bot, event(1, "/start"))
    bot.reset_mock()
    await receive(bot, event(1, "Что умеешь?", 7))
    bot.send_message.assert_not_awaited()
    async with db.connect() as c:
        job = await one(c, "SELECT id FROM jobs")

    typing, draft = asyncio.Event(), asyncio.Event()

    async def show(*args, **kwargs):
        draft.set()
        if unsupported:
            raise AiogramError()

    async def generate(prompt, preview, **kwargs):
        await asyncio.wait_for(typing.wait(), 2)
        preview("Я помогаю")
        await asyncio.wait_for(draft.wait(), 2)
        bot.send_message.assert_not_awaited()
        if not unsupported:
            draft.clear()
            preview("Я помогаю писать")
            preview("Я помогаю писать посты")
            await asyncio.wait_for(draft.wait(), 2)
        return agent.Message(text="Я помогаю писать посты.")

    bot.send_chat_action.side_effect = lambda *a, **kw: typing.set()
    bot.send_message_draft.side_effect = show
    monkeypatch.setattr(agent, "generate", generate)
    await process(bot, job["id"])
    bot.send_chat_action.assert_awaited_once_with(
        1, "typing", message_thread_id=7, request_timeout=2
    )
    drafts = bot.send_message_draft.await_args_list
    assert [call.kwargs["text"] for call in drafts] == (
        ["Я помогаю"] if unsupported else ["Я помогаю", "Я помогаю писать посты"]
    )
    assert all(
        call.args == (1, job["id"]) and call.kwargs["message_thread_id"] == 7 for call in drafts
    )
    bot.send_message.assert_awaited_once_with(1, "Я помогаю писать посты.", message_thread_id=7)


async def test_no_late_preview_after_revoke(db, monkeypatch):
    from src import agent
    from src.access import revoke
    from src.jobs import process

    bot = AsyncMock()
    monkeypatch.setattr(settings, "admins", [1])
    await receive(bot, event(1, "/start"))
    bot.reset_mock()
    await receive(bot, event(1, "Вопрос"))
    async with db.connect() as c:
        job = await one(c, "SELECT id FROM jobs")

    async def generate(prompt, preview, **kwargs):
        async with db.begin() as c:
            await revoke(c, 1)
        preview("Приватный фрагмент")
        await asyncio.sleep(0.1)
        return agent.Message(text="Приватный ответ")

    monkeypatch.setattr(agent, "generate", generate)
    await process(bot, job["id"])
    bot.send_message_draft.assert_not_awaited()
    bot.send_message.assert_not_awaited()


async def test_manual(db, monkeypatch):
    from src.cards import plain

    bot = AsyncMock()
    bot.send_message.return_value.message_id = 33
    monkeypatch.setattr(settings, "admins", [1])
    await receive(bot, event(1, "/start"))
    for t in (2, 3):
        await receive(bot, event(1, "/post", t))
    await receive(bot, event(1, "/cancel", 3))
    text = "Сократи https://example.org"
    await receive(bot, event(1, text, 2))
    await receive(bot, event(1, "продолжение", 2))
    async with db.connect() as c:
        d = await one(c, "SELECT * FROM dialogs WHERE thread=2")
        assert plain(d["document"]) == text
        assert not await one(c, "SELECT id FROM jobs")
    await receive(bot, event(1, thread=2, button=f"ai:{d['id']}:1"))
    await receive(bot, event(1, "Запрос", 2))
    await receive(bot, event(1, "Задание", 3))
    await receive(bot, event(1, "/post", 3))
    assert "/new" in bot.send_message.call_args.args[1]
    async with db.connect() as c:
        assert (await one(c, "SELECT count(*) n FROM jobs"))["n"] == 2


@pytest.mark.parametrize("separator", [" ", "\n"])
async def test_inline_post(db, monkeypatch, separator):
    from src.cards import plain

    bot = AsyncMock()
    bot.send_message.return_value.message_id = 33
    monkeypatch.setattr(settings, "admins", [1])
    await receive(bot, event(1, "/start"))
    text = "Сократи https://example.org\n\nВторой абзац"
    await receive(bot, event(1, f"/post{separator}{text}"))
    await receive(bot, event(1, "/post Другой пост"))
    assert "/new" in bot.send_message.call_args.args[1]
    async with db.connect() as c:
        d = await one(c, "SELECT * FROM dialogs")
        assert d["manual"] and d["waiting"] is None
        assert plain(d["document"]) == text
        assert not await one(c, "SELECT id FROM materials")
        assert not await one(c, "SELECT id FROM jobs")


@pytest.mark.parametrize("kind", ["document", "photo"])
async def test_manual_caption(db, monkeypatch, kind):
    from src.cards import paragraph

    bot = AsyncMock()
    bot.send_message.return_value.message_id = 33
    monkeypatch.setattr(settings, "admins", [1])
    store = AsyncMock()
    monkeypatch.setattr("src.files.store_file", store)
    await receive(bot, event(1, "/start"))
    await receive(bot, event(1, "/post"))
    file = {"file_id": "file", "file_unique_id": "file"}
    media = [dict(file, width=100, height=100)] if kind == "photo" else file
    caption = "Напиши мне в пятницу"
    await receive(bot, event(1, caption=caption, **{kind: media}))
    store.assert_awaited_once()
    async with db.connect() as c:
        d = await one(c, "SELECT * FROM dialogs")
        assert d["manual"] and d["waiting"] is None
        assert d["document"] == paragraph(caption)
        assert d["attachment_id"] is None
        assert not await one(c, "SELECT id FROM jobs")


async def test_limit_allows_manual_post_and_blocks_generation(db, monkeypatch):
    from src.db import run
    from src.usage import LIMIT

    bot = AsyncMock()
    bot.get_chat_member.return_value.status = "creator"
    bot.send_message.return_value.message_id = 33
    monkeypatch.setattr(settings, "admins", [1])
    monkeypatch.setattr(settings, "limit", 0)
    for text in ("/start", "/post", "/cancel"):
        await receive(bot, event(1, text))
    assert "Ввод отменён" in bot.send_message.call_args.args[1]
    async with db.begin() as c:
        await run(c, "UPDATE users SET channel=-1000000000015,connected=now() WHERE id=1")
    for text in ("/post", "Текст"):
        await receive(bot, event(1, text))
    assert bot.send_message.call_args.args[1] == "Текст"
    publish = bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard[0][1]
    await receive(bot, event(1, button=publish.callback_data))
    now = bot.send_rich_message.call_args.kwargs["reply_markup"].inline_keyboard[0][0]
    await receive(bot, event(1, button=now.callback_data))
    await receive(bot, event(1, "Напиши пост", thread=2))
    assert bot.send_message.call_args.args[1] == LIMIT
    async with db.connect() as c:
        assert await one(c, "SELECT id FROM releases WHERE state='pending'")
        assert not await one(c, "SELECT id FROM jobs")


async def test_cancel_delete(db, monkeypatch):
    bot = AsyncMock()
    bot.send_message.return_value.message_id = 33
    monkeypatch.setattr(settings, "admins", [1])
    for text in ("/start", "/post", "Сохранить"):
        await receive(bot, event(1, text))
    async with db.connect() as c:
        d = await one(c, "SELECT * FROM dialogs")
    await receive(bot, event(1, button=f"delete:{d['id']}:1"))
    confirm, keep = bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard[0]
    await receive(bot, event(1, button=keep.callback_data))
    await receive(bot, event(1, button=confirm.callback_data))
    async with db.connect() as c:
        assert (await one(c, "SELECT * FROM dialogs"))["document"] == d["document"]


@pytest.mark.parametrize("source", ["inline", "message", "caption"])
async def test_manual_telegram_formatting(db, monkeypatch, source):
    from src.cards import plain
    from src.rich import render

    bot = AsyncMock()
    bot.send_message.return_value.message_id = 33
    monkeypatch.setattr(settings, "admins", [1])
    monkeypatch.setattr("src.files.store_file", AsyncMock())
    await receive(bot, event(1, "/start"))
    text = "🙂 См.\n\nсайт!"
    url = "https://example.org/wiki/(A)"
    prefix = "/post " if source == "inline" else ""
    if not prefix:
        await receive(bot, event(1, "/post"))
    offset = len(prefix)
    entities = [
        {"type": "bold", "offset": offset + 3, "length": 9},
        {"type": "italic", "offset": offset + 3, "length": 3},
        {"type": "text_link", "offset": offset + 8, "length": 4, "url": url},
        {"type": "text_link", "offset": offset + 12, "length": 1, "url": "tg://user?id=42"},
    ]
    if source == "caption":
        file = {"file_id": "file", "file_unique_id": "file"}
        update = event(1, caption=text, caption_entities=entities, document=file)
    else:
        update = event(1, prefix + text, entities=entities)
    await receive(bot, update)
    async with db.connect() as c:
        d = await one(c, "SELECT * FROM dialogs")
        assert plain(d["document"]) == text
        first, blank, last = d["document"]["content"]
        assert first["content"][1]["marks"] == [{"type": "bold"}, {"type": "italic"}]
        assert not blank.get("content")
        assert last["content"][0]["marks"] == [
            {"type": "bold"},
            {"type": "link", "attrs": {"href": url}},
        ]
        assert last["content"][1] == {"type": "text", "text": "!"}
        assert len((await render(c, d)).blocks or []) == 3
        assert not await one(c, "SELECT id FROM jobs")
        assert not await one(c, "SELECT id FROM materials")


async def test_telegram_links_and_caption_task(db, monkeypatch):
    from src.db import rows

    bot = AsyncMock()
    bot.send_message.return_value.message_id = 33
    monkeypatch.setattr(settings, "admins", [1])
    monkeypatch.setattr("src.files.store_file", AsyncMock())
    await receive(bot, event(1, "/start"))
    visible = "https://example.org/wiki/(A)"
    hidden = "https://example.org/page?"
    await receive(
        bot, event(1, visible, entities=[{"type": "url", "offset": 0, "length": len(visible)}])
    )
    link = {"type": "text_link", "offset": 0, "length": 4, "url": hidden}
    await receive(bot, event(1, "сайт", entities=[link]))
    async with db.connect() as c:
        assert not await one(c, "SELECT id FROM jobs")
        assert [r["name"] for r in await rows(c, "SELECT name FROM materials ORDER BY id")] == [
            visible,
            hidden,
        ]

    prompt = "🙂 Сравни сайт и https://example.org/info"
    file = {"file_id": "file", "file_unique_id": "file"}
    await receive(
        bot, event(1, document=file, caption=prompt, caption_entities=[dict(link, offset=10)])
    )
    async with db.connect() as c:
        job = await one(c, "SELECT * FROM jobs")
        assert job["prompt"] == prompt
        urls = await rows(c, "SELECT name FROM materials WHERE id<=:n ORDER BY id", n=job["cutoff"])
        assert [r["name"] for r in urls] == [visible, hidden, hidden, "https://example.org/info"]


async def test_ai_edit_exits_time_selection(db, monkeypatch):
    from src.db import run

    bot = AsyncMock()
    bot.send_message.return_value.message_id = 33
    monkeypatch.setattr(settings, "admins", [1])
    await receive(bot, event(1, "/start"))
    await receive(bot, event(1, "/post Пост"))
    async with db.begin() as c:
        await run(c, "UPDATE dialogs SET waiting='date',preview='1.date.token',chosen=now()")
        d = await one(c, "SELECT * FROM dialogs")
    await receive(bot, event(1, button=f"ai:{d['id']}:1"))
    await receive(bot, event(1, "Сократи"))
    async with db.connect() as c:
        d = await one(c, "SELECT * FROM dialogs")
        assert d["waiting"] is d["preview"] is d["chosen"] is None
        assert (await one(c, "SELECT prompt FROM jobs"))["prompt"] == "Сократи"


def test_mixed_link_sources_preserve_order_and_visible_text():
    from aiogram.types import MessageEntity

    from src.cards import plain
    from src.telegram_text import chat_links, manual_document

    first = "https://example.net"
    site = "example.org"
    text = f"{first}\n{site}"
    entities = [MessageEntity(type="url", offset=len(first) + 1, length=len(site))]
    assert chat_links(text, entities) == ([first, "https://example.org"], True)
    document = manual_document(text, entities)
    assert plain(document) == text
    assert document["content"][1]["content"][0]["marks"] == [
        {"type": "link", "attrs": {"href": "https://example.org"}}
    ]


@pytest.mark.parametrize("value", ["ftp://host/file", "tg://user?id=1", "mailto:test@example.org"])
def test_non_web_entities_are_plain_text(value):
    from aiogram.types import MessageEntity

    from src.cards import paragraph
    from src.telegram_text import chat_links, manual_document

    entities = [MessageEntity(type="url", offset=0, length=len(value))]
    assert manual_document(value, entities) == paragraph(value)
    assert chat_links(value, entities) == ([], False)
