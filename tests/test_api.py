import hmac
import json
from time import time
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from src.api import router
from src.cards import paragraph, save
from src.config import settings
from src.db import run
from src.dialogs import dialog
from src.usage import LIMIT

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
    app = FastAPI()
    app.include_router(router)
    app.state.bot = AsyncMock()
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
        (signed(age=3601), 401),
        (signed(age=-120), 401),
        (signed(4), 403),
        (signed(3), 403),
    ]:
        response = await client.get("/api/posts", headers={"Authorization": header})
        assert response.status_code == code
        assert "Первый пост" not in response.text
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


async def test_limit(web, monkeypatch):
    client, _, post_id = web
    monkeypatch.setattr(settings, "limit", 0)
    response = await client.get(f"/api/posts/{post_id}")
    assert response.status_code == 429
    assert response.json()["detail"] == LIMIT
