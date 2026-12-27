from fastapi import FastAPI
from aiogram import Bot
from .config import settings
from .db import engine, run

app = FastAPI()
bot = Bot(settings.token) if settings.token else None


@app.get("/health")
async def health():
    async with engine.connect() as c:
        await run(c, "SELECT 1")
    return {"ok": True}
