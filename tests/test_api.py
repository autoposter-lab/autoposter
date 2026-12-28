import asyncio
import hmac
import json
from datetime import timedelta
from time import time
from unittest.mock import AsyncMock
from urllib.parse import urlencode
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from src import files, publishing
from src.api import router
from src.cards import paragraph, save
from src.config import settings
from src.db import run
from src.dialogs import dialog

TOKEN = "123:test"


def signed(owner=1, age=0):
    data = {
        "auth_date": str(int(time()) - age),
        "user": json.dumps({"id": owner, "first_name": "Автор"}),
    }
    message = "\n".join(f"{key}={value}" for key, value in sorted(data.items()))
    key = hmac.digest(b"WebAppData", TOKEN.encode(), "sha256")
    data["hash"] = hmac.digest(key, message.encode(), "sha256").hex()
    return "tma " + urlencode(data)


@pytest.fixture
async def web(db, monkeypatch):
    monkeypatch.setattr(settings, "token", TOKEN)
    monkeypatch.setattr(settings, "username", "test_bot")
    monkeypatch.setattr(settings, "url", "https://test")
    app = FastAPI()
    app.include_router(router)
    app.state.bot = AsyncMock()
    app.state.bot.send_message.return_value.message_id = 17
    async with db.begin() as c:
        await run(c, "INSERT INTO users(id,started) VALUES(1,true),(2,true),(3,false)")
        d = await dialog(c, 1, 77)
        await save(c, d, 0, paragraph("Первый пост"))
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="https://test",
        headers={"Authorization": signed()},
    ) as client:
        yield client, app.state.bot, d["id"]


async def test_login(web, db):
    client, _, post_id = web
    for header, code in [
        ("", 401),
        (signed() + "1", 401),
        (signed(age=86_401), 401),
        (signed(age=-120), 401),
        (signed(4), 403),
        (signed(3), 403),
    ]:
        response = await client.get("/api/posts", headers={"Authorization": header})
        assert response.status_code == code
        assert "Первый пост" not in response.text
    client.headers["Authorization"] = signed(age=86_000)
    result = await client.get(f"/api/posts/{post_id}")
    assert result.json()["document"] == paragraph("Первый пост")
    assert result.headers["cache-control"] == "no-store"
    assert (await client.get("/api/posts")).json()[0]["dialog_url"] == "https://t.me/test_bot/77"

    client.headers["Authorization"] = signed(2)
    assert (await client.get("/api/posts")).json() == []
    assert (await client.get(f"/api/posts/{post_id}")).status_code == 404
    async with db.begin() as c:
        await run(c, "UPDATE users SET valid_after=:later WHERE id=2", later=int(time()) + 60)
    assert (await client.get("/api/posts")).status_code == 401


async def test_manual_edit_works_at_limit(web, monkeypatch):
    client, _, post_id = web
    monkeypatch.setattr(settings, "limit", 0)
    url = f"/api/posts/{post_id}"
    assert (await client.get(url)).status_code == 200
    edit = {"version": 1, "document": paragraph("Авторская правка"), "attachment_id": None}
    assert (await client.put(url, json=edit)).status_code == 200
    assert (await client.get("/api/posts")).json()[0]["title"] == "Авторская правка"


async def test_first_save_and_version(web):
    client, bot, _ = web
    bot.create_forum_topic.return_value.message_thread_id = 78
    data = {"request_id": str(uuid4()), "document": paragraph("Авторский текст")}
    first, retry = await asyncio.gather(*(client.post("/api/posts", json=data) for _ in range(2)))
    assert first.status_code == retry.status_code == 200
    assert first.json() == retry.json()
    bot.create_forum_topic.assert_awaited_once_with(1, "Авторский текст")
    bot.send_message.assert_awaited_once()
    markup = bot.send_message.await_args.kwargs["reply_markup"]
    assert all(button.text != "Доработать с ИИ" for row in markup.inline_keyboard for button in row)
    assert bot.send_message.await_args.kwargs["message_thread_id"] == 78
    url = f"/api/posts/{first.json()['id']}"
    updated = {"version": 1, "document": paragraph("Новое вступление"), "attachment_id": None}
    assert (await client.put(url, json=updated)).json()["version"] == 2
    assert (await client.put(url, json=updated)).status_code == 409
    assert (await client.get(url)).json()["document"] == updated["document"]
    bot.edit_message_text.assert_awaited_once()
    assert bot.edit_message_text.await_args.args[0] == "Новое вступление"
    client.headers["Authorization"] = signed(2)
    assert (await client.put(url, json=updated)).status_code == 404


async def test_empty_and_unconfirmed_topic(web):
    client, bot, _ = web
    data = {"request_id": str(uuid4()), "document": paragraph(" ")}
    assert (await client.post("/api/posts", json=data)).status_code == 422
    bot.create_forum_topic.assert_not_called()
    data["document"] = paragraph("Текст")
    bot.create_forum_topic.side_effect = TimeoutError
    response = await client.post("/api/posts", json=data)
    assert response.status_code == 502
    assert "Текст остался в редакторе" in response.json()["detail"]
    bot.create_forum_topic.assert_awaited_once()
    assert len((await client.get("/api/posts")).json()) == 1


async def test_channel_rights(web, db):
    client, bot, _ = web
    assert (await client.get("/api/channel")).json()["name"] is None
    async with db.begin() as c:
        await run(c, "UPDATE users SET channel=-100123,name='Архив' WHERE id=1")
    imported = (await client.get("/api/channel")).json()
    assert imported["name"] == "Архив"
    assert not imported["connected"]
    bot.get_chat_member.assert_not_called()
    async with db.begin() as c:
        await run(c, "UPDATE users SET connected=now() WHERE id=1")
    bot.get_chat_member.return_value.status = "creator"
    assert (await client.get("/api/channel")).json()["can_publish"]
    bot.get_chat_member.return_value.status = "left"
    channel = (await client.get("/api/channel")).json()
    assert channel["connected"] and not channel["can_publish"]


async def test_filters_cancel_and_republish(web, db, monkeypatch):
    client, bot, post_id = web
    async with db.begin() as c:
        await run(c, "UPDATE users SET channel=-100123,name='Архив',connected=now() WHERE id=1")
        result = await run(
            c,
            """INSERT INTO releases(dialog,channel,version,document,due)
            SELECT id,-100123,version,document,now()+interval '1 day' FROM dialogs RETURNING id""",
        )
        release_id = result.scalar_one()
    assert (await client.get("/api/posts")).json() == []
    edit = {"version": 1, "document": paragraph("Исправление"), "attachment_id": None}
    url = f"/api/posts/{post_id}"
    assert (await client.put(url, json=edit)).status_code == 409
    monkeypatch.setattr(settings, "limit", 0)
    assert (await client.post(url + "/preview?version=1")).status_code == 409
    scheduled = (await client.get("/api/posts?status=scheduled")).json()
    assert scheduled[0]["release_id"] == release_id
    assert scheduled[0]["scheduled_at"]
    cancel = f"/api/releases/{release_id}/cancel"
    assert (await client.post(cancel, headers={"Authorization": signed(2)})).status_code == 422
    assert (await client.post(cancel)).status_code == 200
    assert (await client.get("/api/posts")).json()[0]["id"] == post_id

    async with db.begin() as c:
        await run(c, "UPDATE dialogs SET published=version")
    assert (await client.get("/api/posts")).json() == []
    assert (await client.get("/api/posts?status=published")).json()[0]["id"] == post_id
    bot.get_chat_member.return_value.status = "creator"
    assert (await client.post(url + "/preview")).status_code == 200
    assert bot.send_rich_message.await_args.kwargs["chat_id"] == 1
    assert (await client.put(url, json=edit)).status_code == 200
    assert (await client.post(url + "/preview")).status_code == 409
    assert (await client.post(url + "/preview?version=1")).status_code == 409
    assert (await client.post(url + "/preview?version=2")).status_code == 200
    assert bot.send_rich_message.await_count == 2
    assert (await client.get("/api/posts")).json()[0]["title"] == "Исправление"


async def test_calendar_confirmation(web, db):
    client, bot, _ = web
    bot.get_chat_member.return_value.status = "creator"
    async with db.begin() as c:
        await run(c, "UPDATE users SET channel=-100123,name='Архив',connected=now() WHERE id=1")
        await run(c, "UPDATE dialogs SET waiting='date',preview='1.date.example'")
    url = "/api/calendar/1.date.example"
    assert (await client.get(url, headers={"Authorization": signed(2)})).status_code == 422
    calendar = (await client.get(url)).json()
    assert calendar["title"] == "Первый пост"
    assert (await client.post(url, json={"time": calendar["now"]})).status_code == 422
    later = publishing.local(publishing.now() + timedelta(days=1)).strftime(publishing.ISO_FORMAT)
    response = await client.post(url, json={"time": later})
    assert response.json()["dialog_url"] == "https://t.me/test_bot/77"
    assert bot.send_rich_message.await_args.kwargs["message_thread_id"] == 77
    assert (await client.post(url, json={"time": later})).status_code == 422
    async with db.begin() as c:
        assert (await run(c, "SELECT count(*) FROM releases")).scalar_one() == 0


async def test_archive_check(web, db, monkeypatch):
    client, _, _ = web
    url = "/api/archive"
    data = {"name": "История", "type": "public_channel", "id": 123, "messages": []}
    assert (await client.post(url, content=b"{")).status_code == 422
    assert "всего аккаунта" in (await client.post(url, json={"chats": []})).json()["detail"]
    assert (await client.post("/api/archive", json=data)).status_code == 200
    assert (await client.get("/api/channel")).json()["name"] is None
    async with db.begin() as c:
        await run(c, "UPDATE users SET channel=-1000000000321,name='Заметки' WHERE id=1")
    assert "Заметки" in (await client.post(url, json=data)).json()["detail"]
    monkeypatch.setattr(settings, "export_limit", 5)
    assert (await client.get("/api/channel")).json()["export_limit"] == 5
    assert (await client.post("/api/archive", json=data)).status_code == 413


async def test_archive_status_and_clear(web, db):
    client, bot, _ = web
    data = {
        "name": "История",
        "type": "public_channel",
        "id": 123,
        "messages": [{"id": 9, "date": 1770000000, "text": "Материал"}, {"type": "service"}],
    }
    assert (await client.post("/api/archive", json=data)).status_code == 200
    channel = (await client.get("/api/channel")).json()
    assert channel["name"] == "История" and channel["importing"] and channel["skipped"] == 1
    async with db.begin() as c:
        await run(c, "UPDATE users SET connected=now() WHERE id=1")
    for _ in range(2):
        state = (await client.get("/api/archive")).json()
        assert state["importing"] and state["count"] == 1 and state["skipped"] == 1
    assert (await client.get("/api/archive", headers={"Authorization": signed(2)})).json()[
        "count"
    ] == 0
    bot.get_chat_member.assert_not_called()
    assert (await client.delete("/api/archive")).status_code == 200
    assert not (await client.get("/api/archive")).json()["importing"]
    channel = (await client.get("/api/channel")).json()
    assert channel["name"] == "История" and not channel["importing"]
    async with db.begin() as c:
        assert (await run(c, "SELECT count(*) FROM imports")).scalar_one() == 0


async def test_image_access_and_selection(web, db, monkeypatch):
    client, _, post_id = web
    async with db.begin() as c:
        result = await run(
            c,
            """INSERT INTO materials(dialog,name,mime,object_key)
            VALUES (:d,'График.png','image/png','chart') RETURNING id""",
            d=post_id,
        )
        image = result.scalar_one()
        other = await dialog(c, 1, 200)
        saved = await save(c, other, 0, paragraph("Другой пост"))
    monkeypatch.setattr(files, "get", lambda key: b"chart")
    url = f"/api/files/{image}"
    assert (await client.get(url, headers={"Authorization": signed(2)})).status_code == 422
    response = await client.get(url)
    assert response.content == b"chart" and response.headers["cache-control"] == "no-store"
    document = paragraph("Текст")
    document["content"].append({"type": "attachmentImage", "attrs": {"attachmentId": image}})
    edit = {"version": 1, "document": document, "attachment_id": None}
    assert (await client.put(f"/api/posts/{saved['id']}", json=edit)).status_code == 422
    assert (await client.put(f"/api/posts/{post_id}", json=edit)).json()["document"] == document
