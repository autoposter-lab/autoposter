import procrastinate

from .config import settings

queue = procrastinate.App(
    connector=procrastinate.PsycopgConnector(
        conninfo=settings.database_url.replace("postgresql+psycopg:", "postgresql:")
    )
)


@queue.task(name="work", retry=False)
async def work(kind: str, item_id: int):
    from .main import bot

    if kind == "release":
        from .publishing import deliver

        await deliver(bot, item_id)
    elif kind == "generate":
        from .jobs import process

        await process(bot, item_id)
    elif kind == "import":
        from .archive import process_import

        await process_import(item_id)


async def enqueue(c, kind, item_id, *, dialog=None, due=None):
    connection = (await c.get_raw_connection()).driver_connection
    return await work.configure(
        connection=connection, lock=str(dialog) if dialog else None, schedule_at=due
    ).defer_async(kind=kind, item_id=item_id)


async def worker():
    async with queue.open_async():
        await queue.run_worker_async(concurrency=4)


@queue.periodic(cron="* * * * *")
@queue.task(name="recover")
async def recover(timestamp: int):
    for job in await queue.job_manager.get_stalled_jobs(seconds_since_heartbeat=90):
        if job.task_name == "work":
            await queue.job_manager.retry_job(job)
