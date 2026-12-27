from secrets import compare_digest

from aiogram import Bot
from aiogram.types import Update
from fastapi import FastAPI, HTTPException, Request

from .chat import receive
from .config import settings
from .db import engine, run

app = FastAPI()
bot = Bot(settings.token) if settings.token else None


@app.get("/health")
async def health():
    async with engine.connect() as c:
        await run(c, "SELECT 1")
    return {"ok": True}


@app.post("/telegram")
async def telegram(request: Request):
    secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if (
        not bot
        or not settings.webhook_secret
        or not compare_digest(secret.encode(), settings.webhook_secret.encode())
    ):
        raise HTTPException(403)
    try:
        update = Update.model_validate(await request.json())
    except ValueError:
        raise HTTPException(400) from None
    await receive(bot, update)
    return {"ok": True}
