from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import types

from src import publishing as pub
from src.cards import paragraph, save
from src.db import one, run


@pytest.fixture
def bot():
    bot = AsyncMock()
    bot.id = 7
    bot.send_message.return_value.message_id = 3
    bot.get_chat_member.return_value = SimpleNamespace(
        status="administrator", can_post_messages=True
    )
    bot.get_chat.return_value = types.Chat(type="channel", id=-1000000000015, title="Новости")
    return bot


@pytest.fixture
async def dialog(db):
    async with db.begin() as c:
        await run(c, "INSERT INTO users (id,started) VALUES (42,true)")
        d = await one(c, "INSERT INTO dialogs(owner,thread,title) VALUES(42,5,'Отчёт') RETURNING *")
        return d["id"]


async def load(c, dialog):
    return await one(c, "SELECT * FROM dialogs WHERE id=:id FOR UPDATE", id=dialog)


async def select(c, bot, dialog, channel=-1000000000015):
    await pub.handle(c, bot, await load(c, dialog), None, "connect")
    args = bot.send_message.await_args
    assert "/reset" in args.args[1]
    key = args.kwargs["reply_markup"].keyboard[0][0]
    assert key.request_chat.chat_is_channel
    shared = types.ChatShared(request_id=key.request_chat.request_id, chat_id=channel)
    await pub.handle(c, bot, await load(c, dialog), SimpleNamespace(chat_shared=shared), "")
    return shared


async def test_channel_binding(db, dialog, bot):
    async with db.begin() as c:
        shared = await select(c, bot, dialog)
        assert bot.send_message.await_args_list[-2].kwargs["reply_markup"].remove_keyboard
        with pytest.raises(ValueError, match="заново"):
            await pub.connect(c, bot, await load(c, dialog), shared)
        await select(c, bot, dialog)
        with pytest.raises(ValueError, match="Новости"):
            await select(c, bot, dialog, channel=-1000000000016)
        assert (await one(c, "SELECT channel FROM users"))["channel"] == -1000000000015


@pytest.mark.parametrize(
    "role,allowed", [("creator", True), ("administrator", True), ("member", False)]
)
async def test_author_permissions(bot, role, allowed):
    bot.get_chat_member.side_effect = [
        bot.get_chat_member.return_value,
        SimpleNamespace(status=role, can_post_messages=True),
    ]
    if allowed:
        await pub.rights(bot, 42, -15)
    else:
        with pytest.raises(ValueError, match="автора"):
            await pub.rights(bot, 42, -15)


async def test_bot_cannot_post(bot):
    bot.get_chat_member.return_value.can_post_messages = False
    with pytest.raises(ValueError, match="бота"):
        await pub.rights(bot, 42, -15)


async def prepare(c, bot, dialog, manual=False):

    d = await save(c, await load(c, dialog), 0, paragraph("Тест"), manual=manual)
    await select(c, bot, dialog)
    await pub.preview(c, bot, d)
    return await load(c, dialog)


async def press(c, bot, dialog, action):
    return await pub.handle(
        c, bot, await load(c, dialog), SimpleNamespace(chat_shared=None, message_id=17), action
    )


async def test_connect_from_preview_and_back(db, dialog, bot):

    async with db.begin() as c:
        d = await save(c, await load(c, dialog), 0, paragraph("Тест"))
        await press(c, bot, dialog, f"publish:{dialog}:1")
        key = (await load(c, dialog))["channel_request"]
        shared = types.ChatShared(request_id=key, chat_id=-1000000000015)
        await pub.handle(c, bot, await load(c, dialog), SimpleNamespace(chat_shared=shared), "")
        token = (await load(c, dialog))["preview"]
        assert bot.send_rich_message.await_args.kwargs["chat_id"] == 42
        await press(c, bot, dialog, f"back:{token}")
        with pytest.raises(ValueError, match="устарел"):
            await press(c, bot, dialog, f"now:{token}")
        await pub.preview(c, bot, d)
        token = (await load(c, dialog))["preview"]
        await save(c, d, 1, paragraph("Правка"))
        with pytest.raises(ValueError, match="устарел"):
            await press(c, bot, dialog, f"now:{token}")
        assert not await one(c, "SELECT id FROM releases")


@pytest.mark.parametrize("edit_fails", [False, True])
async def test_back_returns_current_actions_at_preview(db, dialog, bot, edit_fails):
    async with db.begin() as c:
        d = await prepare(c, bot, dialog, manual=True)
        await run(c, "UPDATE dialogs SET card=10 WHERE id=:id", id=dialog)
        bot.reset_mock()
        if edit_fails:
            bot.edit_message_text.side_effect = TimeoutError()
        await press(c, bot, dialog, f"back:{d['preview']}")
        restored = await load(c, dialog)
        assert restored["preview"] is None
        assert restored["card"] == (3 if edit_fails else 17)
        if edit_fails:
            assert bot.send_message.await_args.kwargs["message_thread_id"] == 5
            markup = bot.send_message.await_args.kwargs["reply_markup"]
        else:
            bot.send_message.assert_not_awaited()
            assert bot.edit_message_text.await_args.kwargs["message_id"] == 17
            markup = bot.edit_message_text.await_args.kwargs["reply_markup"]
        actions = [b.text for row in markup.inline_keyboard for b in row]
        assert actions == ["Редактировать", "Опубликовать", "Удалить", "Доработать с ИИ"]
        cleared = {
            call.kwargs["message_id"] for call in bot.edit_message_reply_markup.await_args_list
        }
        assert cleared == ({10, 17} if edit_fails else {10})


async def test_concurrent_confirmations(db, dialog, bot, monkeypatch):
    import asyncio

    enqueue = AsyncMock()
    monkeypatch.setattr(pub, "enqueue", enqueue)
    async with db.begin() as c:
        d = await prepare(c, bot, dialog)

    async def confirm():
        async with db.begin() as c:
            await run(c, "SELECT id FROM users WHERE id=42 FOR UPDATE")
            return await press(c, bot, dialog, f"now:{d['preview']}")

    outcomes = await asyncio.gather(confirm(), confirm(), return_exceptions=True)
    assert outcomes.count(True) == 1
    assert any(isinstance(result, ValueError) for result in outcomes)
    async with db.begin() as c:
        release = await one(c, "SELECT * FROM releases")
        assert release["document"] == d["document"]
        assert release["state"] == "pending"
    enqueue.assert_awaited_once()


async def queued(db, bot, dialog, manual=False):
    async with db.begin() as c:
        d = await prepare(c, bot, dialog, manual=manual)
        await press(c, bot, dialog, f"now:{d['preview']}")
        return (await one(c, "SELECT id FROM releases"))["id"]


@pytest.mark.parametrize("manual", [True, False])
async def test_delivery_matches_preview_once(db, bot, dialog, manual, monkeypatch):
    archive = AsyncMock()
    monkeypatch.setattr(pub, "archive", archive)
    bot.send_rich_message.return_value = types.Message.model_validate(
        {
            "message_id": 77,
            "date": 1700000000,
            "chat": {"id": -1000000000015, "type": "channel", "title": "Новости"},
        }
    )
    release = await queued(db, bot, dialog, manual)
    await pub.deliver(bot, release)
    await pub.deliver(bot, release)
    view, sent = bot.send_rich_message.await_args_list
    assert sent.kwargs == {"chat_id": -1000000000015, "rich_message": view.kwargs["rich_message"]}
    async with db.begin() as c:
        row = await one(c, "SELECT * FROM releases")
        assert row["message_id"] == 77 and row["state"] == "sent" and row["attempt"] == 1
        assert (await load(c, dialog))["published"] == 1
        assert not (await load(c, dialog))["manual"]
    assert "Новости" in bot.send_message.await_args.args[1]
    archive.assert_awaited_once()


async def test_revoked_after_preview(db, bot, dialog):
    release = await queued(db, bot, dialog)
    bot.get_chat_member.return_value.can_post_messages = False
    await pub.deliver(bot, release)
    bot.get_chat_member.return_value.can_post_messages = True
    await pub.deliver(bot, release)
    assert bot.send_rich_message.await_count == 1
    async with db.begin() as c:
        assert (await one(c, "SELECT state FROM releases"))["state"] == "failed"


@pytest.mark.parametrize("failure", ["failed", "unknown", "crash"])
async def test_failure_does_not_repeat(db, bot, dialog, failure):
    from asyncio import CancelledError

    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import SendMessage

    release = await queued(db, bot, dialog)
    bot.send_rich_message.side_effect = {
        "failed": TelegramBadRequest(
            method=SendMessage(chat_id=42, text="post"), message="Bad Request"
        ),
        "unknown": TimeoutError(),
        "crash": CancelledError(),
    }[failure]
    if failure == "crash":
        with pytest.raises(CancelledError):
            await pub.deliver(bot, release)
        async with db.begin() as c:
            assert (await one(c, "SELECT state FROM releases"))["state"] == "sending"
    else:
        await pub.deliver(bot, release)
    await pub.deliver(bot, release)
    assert bot.send_rich_message.await_count == 2
    async with db.begin() as c:
        assert (await load(c, dialog))["document"] == paragraph("Тест")
        row = await one(c, "SELECT * FROM releases")
        assert row["message_id"] is None
        if failure == "failed":
            assert row["state"] == "failed" and "Bad Request" in bot.send_message.await_args.args[1]
        else:
            assert (
                row["state"] == "unknown"
                and "Проверьте канал" in bot.send_message.await_args.args[1]
            )


@pytest.fixture
def clock(monkeypatch):
    from datetime import UTC, datetime

    current = [datetime(2030, 1, 1, 15, 0, tzinfo=UTC)]
    monkeypatch.setattr(pub, "now", lambda: current[0])
    monkeypatch.setattr(pub.settings, "timezone", "Europe/Moscow")
    return current


async def enter(c, bot, dialog, text):
    await pub.handle(
        c, bot, await load(c, dialog), SimpleNamespace(chat_shared=None, text=text), ""
    )
    return await load(c, dialog)


@pytest.mark.parametrize("manual", [True, False])
async def test_last_selected_time_only(db, bot, dialog, manual, clock):
    async with db.begin() as c:
        d = await prepare(c, bot, dialog, manual)
        await press(c, bot, dialog, f"plan:{d['preview']}")
        for value in ("завтра", "31.02.2030 18:30", "01.01.2030 18:00"):
            with pytest.raises(ValueError, match="Europe/Moscow"):
                await enter(c, bot, dialog, value)
        first = await enter(c, bot, dialog, "01.01.2030 18:30")
        assert "18:30" in bot.send_message.await_args.args[1]
        await press(c, bot, dialog, f"change:{first['preview']}")
        last = await enter(c, bot, dialog, "01.01.2030 19:45")
        with pytest.raises(ValueError, match="устарел"):
            await press(c, bot, dialog, f"schedule:{first['preview']}")
        assert not await one(c, "SELECT id FROM releases")
        await press(c, bot, dialog, f"schedule:{last['preview']}")
        assert (await one(c, "SELECT due FROM releases"))["due"] == clock[0].replace(
            hour=16, minute=45
        )


async def test_exit_time_and_expired_confirmation(db, bot, dialog, clock):
    async with db.begin() as c:
        await prepare(c, bot, dialog)
        for action in ("/cancel", "abort", "return", "expired"):
            d = await load(c, dialog)
            await press(c, bot, dialog, f"plan:{d['preview']}")
            d = await load(c, dialog)
            if action == "/cancel":
                await press(c, bot, dialog, action)
            elif action == "abort":
                await press(c, bot, dialog, f"abort:{d['preview']}")
            else:
                d = await enter(c, bot, dialog, "01.01.2030 18:01")
                if action == "return":
                    await press(c, bot, dialog, f"return:{d['preview']}")
                    bot.edit_message_reply_markup.assert_awaited_with(chat_id=42, message_id=17)
                else:
                    clock[0] = clock[0].replace(minute=1)
                    await press(c, bot, dialog, f"schedule:{d['preview']}")
                    assert (await load(c, dialog))["waiting"] == "date"
            assert not await one(c, "SELECT id FROM releases")


@pytest.mark.parametrize(
    "action,failure",
    [("/cancel", "право"), ("Отмена", "недоступен"), ("abort", "право"), ("return", "недоступен")],
)
async def test_cancel_time_when_preview_fails(db, bot, dialog, clock, action, failure):
    async with db.begin() as c:
        d = await prepare(c, bot, dialog)
        await press(c, bot, dialog, f"plan:{d['preview']}")
        d = await enter(c, bot, dialog, "01.01.2030 18:30")
        if action != "return":
            await press(c, bot, dialog, f"change:{d['preview']}")
            d = await load(c, dialog)
        if failure == "право":
            bot.get_chat_member.return_value.can_post_messages = False
        else:
            await run(c, "UPDATE dialogs SET attachment_id=42 WHERE id=:d", d=dialog)
        with pytest.raises(ValueError, match=f"Выбор времени отменён.*{failure}"):
            if action == "Отмена":
                await enter(c, bot, dialog, action)
            elif action == "/cancel":
                await press(c, bot, dialog, action)
            else:
                await press(c, bot, dialog, f"{action}:{d['preview']}")
        after = await load(c, dialog)
        assert after["waiting"] is after["preview"] is after["chosen"] is None
        assert not await one(c, "SELECT id FROM releases")


@pytest.mark.parametrize("outcome", ["cancel", "success", "revoke"])
async def test_scheduled_release(db, bot, dialog, clock, outcome):
    async with db.begin() as c:
        d = await prepare(c, bot, dialog)
        await press(c, bot, dialog, f"plan:{d['preview']}")
        d = await enter(c, bot, dialog, "01.01.2030 18:30")
        await press(c, bot, dialog, f"schedule:{d['preview']}")
        release = await one(c, "SELECT * FROM releases")
        rid = release["id"]
        job = await one(
            c,
            """SELECT scheduled_at,lock FROM procrastinate_jobs
             WHERE args->>'kind'='release' AND args->>'item_id'=:id""",
            id=str(rid),
        )
        assert job["scheduled_at"] == release["due"] and job["lock"] is None
        with pytest.raises(ValueError, match="отмените"):
            await save(c, d, 1, paragraph("Поздний ответ"))

    bot.send_rich_message.reset_mock()
    await pub.deliver(bot, rid)
    bot.send_rich_message.assert_not_awaited()
    if outcome == "cancel":
        async with db.begin() as c:
            with pytest.raises(ValueError, match="не найдена"):
                await pub.cancel(c, bot, 43, rid)
            await press(c, bot, dialog, f"stop:{rid}")
    elif outcome == "revoke":
        bot.get_chat_member.return_value.can_post_messages = False
    else:
        bot.send_rich_message.return_value = types.Message.model_validate(
            {
                "message_id": 77,
                "date": int(clock[0].timestamp()) + 3600,
                "text": "Тест",
                "chat": {"id": -1000000000015, "type": "channel", "title": "Новости"},
            }
        )

    clock[0] = clock[0].replace(hour=16)
    await pub.deliver(bot, rid)
    if outcome == "success":
        bot.send_rich_message.assert_awaited_once()
        async with db.begin() as c:
            assert (await one(c, "SELECT body FROM posts WHERE owner=42 AND message_id=77"))[
                "body"
            ] == "Тест"
    else:
        bot.send_rich_message.assert_not_awaited()


async def test_calendar_only_submits_to_original_topic(db, bot, dialog, clock):
    async with db.begin() as c:
        d = await prepare(c, bot, dialog)
        await press(c, bot, dialog, f"plan:{d['preview']}")
        token = (await load(c, dialog))["preview"]
        button = bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
        assert button.web_app.url.endswith(f"?calendar={token}")
        view = await pub.calendar(c, 42, token)
        assert view["channel"] == "Новости" and view["now"] == "2030-01-01T18:00"
        assert view["selected"] is None
        with pytest.raises(ValueError, match="устарел"):
            await pub.choose_time(c, bot, 43, token, "2030-01-01T18:30")
        with pytest.raises(ValueError, match="будущую"):
            await pub.choose_time(c, bot, 42, token, "2030-01-01T18:00")
        result = await pub.choose_time(c, bot, 42, token, "2030-01-01T18:30")
        assert result["dialog_url"].endswith("/5")
        assert bot.send_rich_message.await_args.kwargs["message_thread_id"] == 5
        prompt = bot.send_message.await_args.args[1]
        assert "18:30" in prompt
        chosen = (await load(c, dialog))["preview"]
        await press(c, bot, dialog, f"change:{chosen}")
        token = (await load(c, dialog))["preview"]
        assert (await pub.calendar(c, 42, token))["selected"] == "2030-01-01T18:30"
        d = await enter(c, bot, dialog, "01.01.2030 18:30")
        assert bot.send_message.await_args.args[1] == prompt
        await press(c, bot, dialog, f"change:{d['preview']}")
        token = (await load(c, dialog))["preview"]
        await press(c, bot, dialog, "/cancel")
        with pytest.raises(ValueError, match="устарел"):
            await pub.choose_time(c, bot, 42, token, "2030-01-01T18:30")
        assert not await one(c, "SELECT id FROM releases")


async def material(c, dialog, name, mime):
    row = await one(
        c,
        """INSERT INTO materials(dialog,name,mime,object_key)
        VALUES(:d,:name,:mime,:name) RETURNING id""",
        d=dialog,
        name=name,
        mime=mime,
    )
    return row["id"]


async def illustrated(c, dialog):
    content = []
    for label in ["A", "B"]:
        content.extend(paragraph(label)["content"])
        image = await material(c, dialog, f"{label}.jpg", "image/jpeg")
        content.append({"type": "attachmentImage", "attrs": {"attachmentId": image}})
    return {"type": "doc", "content": content}


async def test_moved_image_and_missing_file(db, bot, dialog, monkeypatch):
    from src.agent.generation import build_document

    monkeypatch.setattr("src.files.get", lambda key: key.encode())
    async with db.begin() as c:
        doc = await illustrated(c, dialog)
        moved = build_document([1, 4, 3, 2], doc["content"])
        d = await save(c, await load(c, dialog), 0, moved)
        await select(c, bot, dialog)
        await pub.preview(c, bot, d)
        data = bot.send_rich_message.await_args.kwargs["rich_message"]
        assert [b.photo.media.filename for b in data.blocks if b.type == "photo"] == [
            "B.jpg",
            "A.jpg",
        ]
        assert [b.text for b in data.blocks if b.type == "paragraph"] == [["A"], ["B"]]
        d = await load(c, dialog)
        await press(c, bot, dialog, f"now:{d['preview']}")
        release = await one(c, "SELECT * FROM releases")
        await run(c, "DELETE FROM materials WHERE name='A.jpg'")

    await pub.deliver(bot, release["id"])
    bot.send_rich_message.assert_awaited_once()
    assert "недоступен" in bot.send_message.await_args.args[1]
    async with db.begin() as c:
        assert (await load(c, dialog))["document"] == moved


async def test_selected_pdf_only(db, bot, dialog, monkeypatch):
    from unittest.mock import Mock

    read = Mock(side_effect=lambda key: key.encode())
    monkeypatch.setattr("src.files.get", read)
    async with db.begin() as c:
        doc = await illustrated(c, dialog)
        private = await material(c, dialog, "private.pdf", "application/pdf")
        public = await material(c, dialog, "public.pdf", "application/pdf")
        d = await save(c, await load(c, dialog), 0, doc, private)
        d = await save(c, d, 1, doc, public)
        await select(c, bot, dialog)
        await pub.preview(c, bot, d)
        token = (await load(c, dialog))["preview"]
        await press(c, bot, dialog, f"now:{token}")
        release = await one(c, "SELECT * FROM releases")
        assert read.call_count == 3

    bot.send_rich_message.return_value = types.Message.model_validate(
        {
            "message_id": 77,
            "date": int(pub.now().timestamp()) + 1,
            "text": "Тест",
            "chat": {"id": -1000000000015, "type": "channel", "title": "Новости"},
        }
    )
    await pub.deliver(bot, release["id"])
    view, sent = bot.send_rich_message.await_args_list
    assert read.call_count == 6
    assert "reply_markup" not in sent.kwargs
    for call in (view, sent):
        blocks = call.kwargs["rich_message"].blocks
        assert [b.type for b in blocks] == ["paragraph", "photo", "paragraph", "photo", "document"]
        assert [b.photo.media.filename for b in (blocks[1], blocks[3])] == ["A.jpg", "B.jpg"]
        assert blocks[-1].document.media.filename == "public.pdf"
        assert blocks[-1].document.media.data == b"public.pdf"


async def test_failed_time_preview_cannot_confirm(db, bot, dialog, clock):
    async with db.begin() as c:
        d = await prepare(c, bot, dialog)
        await press(c, bot, dialog, f"plan:{d['preview']}")
        before = await load(c, dialog)
        bot.send_rich_message.side_effect = TimeoutError()
        with pytest.raises(ValueError, match="показать пост"):
            await enter(c, bot, dialog, "01.01.2030 18:30")
        markup = bot.send_rich_message.await_args.kwargs["reply_markup"]
        after = await load(c, dialog)
        assert before["preview"] == after["preview"]
        assert after["waiting"] == "date" and after["chosen"] is None
        with pytest.raises(ValueError, match="устарел"):
            await press(c, bot, dialog, markup.inline_keyboard[0][0].callback_data)
        assert not await one(c, "SELECT id FROM releases")


async def test_notification_timeout_does_not_restore_cancelled_release(db, bot, dialog, clock):
    async with db.begin() as c:
        d = await prepare(c, bot, dialog)
        await press(c, bot, dialog, f"plan:{d['preview']}")
        d = await enter(c, bot, dialog, "01.01.2030 18:30")
        await press(c, bot, dialog, f"schedule:{d['preview']}")
        release = await one(c, "SELECT id FROM releases")
        bot.send_message.side_effect = TimeoutError()
        await pub.cancel(c, bot, 42, release["id"])
    bot.send_rich_message.reset_mock()
    clock[0] = clock[0].replace(hour=16)
    await pub.deliver(bot, release["id"])
    bot.send_rich_message.assert_not_awaited()
    async with db.connect() as c:
        assert (await one(c, "SELECT state FROM releases"))["state"] == "cancelled"


async def test_archive_failure_keeps_success_and_message_number(db, bot, dialog, monkeypatch):
    from src import archive

    monkeypatch.setattr(archive, "sent", AsyncMock(side_effect=RuntimeError("test")))
    release = await queued(db, bot, dialog)
    bot.send_rich_message.return_value = types.Message.model_validate(
        {
            "message_id": 77,
            "date": 1700000000,
            "text": "Тест",
            "chat": {"id": -1000000000015, "type": "channel", "title": "Новости"},
        }
    )
    await pub.deliver(bot, release)
    await pub.deliver(bot, release)
    assert bot.send_rich_message.await_count == 2
    assert "обновить архив" in bot.send_message.await_args.args[1]
    async with db.connect() as c:
        row = await one(c, "SELECT * FROM releases")
        assert row["state"] == "sent" and row["message_id"] == 77


async def test_confirm_rejects_removed_document(db, bot, dialog, monkeypatch):
    monkeypatch.setattr("src.files.get", lambda key: key.encode())
    async with db.begin() as c:
        attachment = await material(c, dialog, "public.pdf", "application/pdf")
        d = await save(c, await load(c, dialog), 0, paragraph("Текст"), attachment)
        await select(c, bot, dialog)
        await pub.preview(c, bot, d)
        token = (await load(c, dialog))["preview"]
        await run(c, "DELETE FROM materials WHERE id=:id", id=attachment)
        with pytest.raises(ValueError, match="документ"):
            await press(c, bot, dialog, f"now:{token}")
        assert not await one(c, "SELECT id FROM releases")
