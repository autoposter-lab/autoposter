from contextlib import asynccontextmanager
from dataclasses import dataclass
from time import monotonic

from .config import settings
from .db import engine, one, run

LIMIT = "Лимит на сегодня исчерпан. Возвращайтесь завтра."


def request_cost(model: str, operation: str, usage: dict) -> float | None:
    prices = settings.prices.get(model)
    inp, out = usage.get("input_tokens"), usage.get("output_tokens")
    if not prices or inp is None or out is None:
        return usage.get("cost")

    input_price, output_price = prices[:2]
    if model == "gpt-6-luna":
        if inp > 272_000:
            input_price *= 2
            output_price *= 1.5
        # Вход уже включает чтение из кэша и запись на 30 минут.
        read = usage.get("cache_read_tokens", 0)
        write = usage.get("cache_write_tokens", 0)
        inp = inp - read - write + read * 0.1 + write * 1.25

    cost = (inp * input_price + out * output_price) / 1_000_000
    if operation == "web" and len(prices) > 2:
        cost += prices[2]
    return cost


async def limited(c, owner):
    if settings.limit is None:
        return False
    row = await one(
        c,
        """SELECT coalesce(sum(cost),0) AS spent FROM expenses WHERE owner=:owner
        AND started >= date_trunc('day',now(),'UTC')""",
        owner=owner,
    )
    return float(row["spent"]) >= settings.limit


@dataclass
class Meter:
    owner: int
    kind: str
    item_id: int
    attempt: int
    count: int = 0

    def remaining(self):
        return settings.max_calls - self.count

    @asynccontextmanager
    async def __call__(self, model, operation):
        owner = self.owner
        async with engine.begin() as c:
            if not await one(
                c, "SELECT id FROM users WHERE id=:o AND active AND started FOR UPDATE", o=owner
            ):
                raise ValueError("Нет доступа")
            if await limited(c, owner):
                raise ValueError(LIMIT)
            if self.kind == "generate" and self.remaining() <= 0:
                raise ValueError("Исчерпано число вызовов для задания.")
            # Отметка должна пережить остановку процесса до первого ответа поставщика.
            sql = """UPDATE jobs SET state='paid' WHERE id=:id AND attempt=:a AND state IN ('working','paid')
                AND dialog IN (SELECT id FROM dialogs WHERE owner=:o) RETURNING id"""
            if self.kind == "import":
                sql = """UPDATE imports SET state='paid' WHERE id=:id AND owner=:o AND attempt=:a
                    AND state IN ('working','paid') RETURNING id"""
            if not await one(c, sql, id=self.item_id, o=owner, a=self.attempt):
                raise ValueError("Задание отменено.")
            row = await one(
                c,
                "INSERT INTO expenses(owner,model,kind) VALUES(:o,:m,:k) RETURNING id",
                o=owner,
                m=model,
                k=operation,
            )
        self.count += 1
        start = monotonic()
        usage: dict = {}
        failed = True
        try:
            yield usage
            failed = False
        finally:
            async with engine.begin() as c:
                await run(
                    c,
                    """UPDATE expenses SET input_tokens=CASE WHEN owner IS NOT NULL THEN CAST(:i AS bigint) END,
                    cache_read_tokens=CASE WHEN owner IS NOT NULL THEN CAST(:read AS bigint) END,
                    cache_write_tokens=CASE WHEN owner IS NOT NULL THEN CAST(:write AS bigint) END,
                    output_tokens=CASE WHEN owner IS NOT NULL THEN CAST(:o AS bigint) END,cost=:cost,
                    duration=CASE WHEN owner IS NOT NULL THEN CAST(:t AS float) END,failed=CASE WHEN owner IS NOT NULL THEN CAST(:failed AS boolean) END WHERE id=:id""",
                    i=usage.get("input_tokens"),
                    o=usage.get("output_tokens"),
                    read=usage.get("cache_read_tokens"),
                    write=usage.get("cache_write_tokens"),
                    cost=request_cost(model, operation, usage),
                    t=monotonic() - start,
                    failed=failed,
                    id=row["id"],
                )
