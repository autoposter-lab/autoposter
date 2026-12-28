import logging
from functools import partial

from aiogram.exceptions import AiogramError

from . import agent
from .agent.history import History
from .cards import card, plain, save
from .config import settings
from .db import engine, one, rows, run
from .progress import progress
from .usage import Meter


async def active_dialog(c, job):
    owner = job["owner"]
    if not await one(
        c, "SELECT id FROM users WHERE id=:id AND active AND started FOR UPDATE", id=owner
    ):
        return None
    return await one(
        c,
        "SELECT * FROM dialogs WHERE id=:id AND owner=:o FOR UPDATE",
        id=job["dialog"],
        o=owner,
    )


async def notify(bot, job, text, draft_version=None):
    # Результат уже сохранён. За это время автор мог удалить пост или лишиться доступа.
    async with engine.begin() as c:
        d = await active_dialog(c, job)
        if not d or (draft_version is not None and d["version"] != draft_version):
            return
        try:
            if draft_version is not None:
                await card(c, bot, d)
            for i in range(0, len(text), 4000):
                await bot.send_message(
                    d["owner"], text[i : i + 4000], message_thread_id=d["thread"] or None
                )
        except (AiogramError, OSError):
            logging.getLogger(__name__).warning("Не удалось доставить ответ задания %s", job["id"])


async def process(bot, item_id):
    async with engine.begin() as c:
        job = await one(
            c,
            """SELECT j.*,d.owner,d.thread,d.document,d.attachment_id,d.version AS current_version
            FROM jobs j JOIN dialogs d ON d.id=j.dialog JOIN users u ON u.id=d.owner
            WHERE j.id=:id AND u.active AND u.started AND j.state IN ('queued','working','paid')
            FOR UPDATE OF j""",
            id=item_id,
        )
        if not job:
            return
        owner = job["owner"]
        attempt = job["attempt"] + 1
        if job["state"] == "paid":
            await run(c, "UPDATE jobs SET state='failed' WHERE id=:id", id=item_id)
        else:
            await run(
                c,
                "UPDATE jobs SET attempt=:a,state='working',version=:v WHERE id=:id",
                a=attempt,
                v=job["current_version"],
                id=item_id,
            )
        saved = await one(
            c,
            "SELECT messages,version,model FROM dialog_contexts WHERE dialog=:d",
            d=job["dialog"],
        )
        history = History()
        if saved:
            history = History.load(saved["messages"], saved["version"] != job["current_version"])
        if not saved or saved["model"] != settings.model:
            # Резюме прежней модели нельзя перенести. Берём последние полные пары
            # реплик в пределах порога, считая байты UTF-8 верхней оценкой токенов.
            history = History(sources=history.sources)
            recent = await rows(
                c,
                """SELECT prompt,answer FROM (
                    SELECT id,prompt,answer,
                        sum(octet_length(prompt)+octet_length(answer)) OVER (ORDER BY id DESC) AS bytes
                    FROM jobs WHERE dialog=:d AND id<:id AND state='done'
                ) AS recent WHERE bytes<=:budget ORDER BY id""",
                d=job["dialog"],
                id=item_id,
                budget=settings.compact_tokens,
            )
            for row in recent:
                history.append(row["prompt"], row["answer"])
        links = await rows(
            c,
            """SELECT name FROM materials WHERE dialog=:d AND id<=:cutoff AND mime='url' ORDER BY id""",
            d=job["dialog"],
            cutoff=job["cutoff"],
        )
    if job["state"] == "paid":
        await notify(bot, job, "Ответ модели не подтверждён. Повторите просьбу.")
        return
    from .files import load_material, materials
    from .search import lookup

    paid = Meter(owner, "generate", item_id, attempt)
    result = None
    error = ""
    try:
        async with progress(bot, job, attempt) as preview:
            result = await agent.generate(
                job["prompt"],
                history=history,
                document=job["document"],
                urls=[r["name"] for r in links],
                materials=partial(materials, owner, job["dialog"], job["cutoff"]),
                load_material=partial(load_material, owner, job["dialog"], job["cutoff"]),
                compact_tokens=settings.compact_tokens,
                archive=partial(lookup, owner, paid),
                paid=paid,
                model=settings.model,
                api_key=settings.api_key,
                timeout=settings.timeout,
                preview=preview,
            )
    except ValueError as exc:
        error = str(exc)
    except (RuntimeError, OSError, TimeoutError):
        error = "Не удалось обработать задание. Повторите просьбу."
    async with engine.begin() as c:
        d = await active_dialog(c, job)
        if not d or not await one(
            c,
            """SELECT id FROM jobs WHERE id=:id AND attempt=:a
            AND state IN ('working','paid') FOR UPDATE""",
            id=item_id,
            a=attempt,
        ):
            return
        answer = result.text if result else ""
        version = job["current_version"]
        if isinstance(result, agent.Draft):
            try:
                fresh = await save(
                    c, d, job["current_version"], result.document, job["attachment_id"]
                )
                version = fresh["version"]
                answer = (plain(result.document) + "\n" + result.text).strip()
            except ValueError as exc:
                error = str(exc)
        if not error and not history.document_changed:
            await run(
                c,
                """INSERT INTO dialog_contexts(dialog,model,version,messages) VALUES(:d,:m,:v,:data)
                ON CONFLICT(dialog) DO UPDATE SET model=excluded.model,
                    version=excluded.version,messages=excluded.messages""",
                d=job["dialog"],
                m=settings.model,
                v=version,
                data=history.dump(),
            )
        await run(
            c,
            "UPDATE jobs SET state=:state,answer=:answer WHERE id=:id",
            state="failed" if error else "done",
            answer=None if error else answer,
            id=item_id,
        )

    text = error or (result.text if result else "")
    await notify(bot, job, text, version if isinstance(result, agent.Draft) and not error else None)
