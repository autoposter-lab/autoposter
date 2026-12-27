from contextlib import asynccontextmanager
from pathlib import Path
from secrets import compare_digest

from aiogram import Bot
from aiogram.types import Update
from fastapi import FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles

from .api import router
from .chat import receive
from .config import settings
from .db import engine, run
from .onboarding import DESCRIPTION, ensure_bot_settings


@asynccontextmanager
async def lifespan(app: FastAPI):
    bot = app.state.bot
    if bot is None:
        yield
        return
    async with bot.context():
        await ensure_bot_settings(bot)
        yield


app = FastAPI(lifespan=lifespan)
bot = Bot(settings.token) if settings.token else None
app.state.bot = bot
app.include_router(router)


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


@app.get("/privacy")
async def privacy():
    return {"processing": DESCRIPTION, "retention": settings.retention, "contact": settings.contact}


if Path("web/dist").is_dir():
    app.mount("/", StaticFiles(directory="web/dist", html=True))
