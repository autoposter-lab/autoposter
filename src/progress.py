"""Временные обновления в личном чате. Итоговое сообщение отправляет обработчик задания."""

import asyncio
from contextlib import asynccontextmanager, suppress

from aiogram.exceptions import AiogramError

from .db import engine, one


@asynccontextmanager
async def progress(bot, job, attempt):
    owner, thread = job["owner"], job["thread"] or None
    changed = asyncio.Event()
    finished = asyncio.Event()
    latest = ""

    def update(text: str):
        nonlocal latest
        # Пока Telegram принимает один фрагмент, оставляем только самый свежий.
        text = text[:4000]
        if text != latest:
            latest = text
            changed.set()

    async def show():
        drafts = True
        while not finished.is_set():
            if not latest or not drafts:
                with suppress(AiogramError, TimeoutError):
                    await bot.send_chat_action(
                        owner, "typing", message_thread_id=thread, request_timeout=2
                    )
                with suppress(TimeoutError):
                    await asyncio.wait_for((changed if drafts else finished).wait(), 4)
                continue

            if not changed.is_set():
                await changed.wait()
                continue

            # После сброса, отзыва доступа или смены версии не показываем поздние фрагменты.
            async with engine.begin() as c:
                active = await one(
                    c,
                    """SELECT j.id FROM jobs j JOIN dialogs d ON j.dialog=d.id
                    JOIN users u ON d.owner=u.id WHERE j.id=:id AND j.attempt=:attempt
                    AND j.state IN ('working','paid') AND u.active AND u.started
                    AND d.version=j.version FOR SHARE OF u,d,j""",
                    id=job["id"],
                    attempt=attempt,
                )
                if not active or finished.is_set():
                    return
                changed.clear()
                try:
                    await bot.send_message_draft(
                        owner, job["id"], text=latest, message_thread_id=thread, request_timeout=2
                    )
                except (AiogramError, TimeoutError):
                    drafts = False
            with suppress(TimeoutError):
                await asyncio.wait_for(finished.wait(), 0.8)

    task = asyncio.create_task(show())
    try:
        yield update
    finally:
        # Не даём запоздалому обновлению появиться после постоянного сообщения.
        finished.set()
        changed.set()
        await task
