from contextlib import asynccontextmanager
from dataclasses import dataclass
from time import monotonic

from .config import settings
from .db import engine, one, run

LIMIT = "Лимит на сегодня исчерпан. Возвращайтесь завтра."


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
            inp, out = usage.get("input_tokens"), usage.get("output_tokens")
            cost = usage.get("cost")
            prices = settings.prices.get(model)
            if prices and inp is not None and out is not None:
                cost = (inp * prices[0] + out * prices[1]) / 1_000_000
                if operation == "web" and len(prices) > 2:
                    cost += prices[2]
            async with engine.begin() as c:
                await run(
                    c,
                    """UPDATE expenses SET input_tokens=CASE WHEN owner IS NOT NULL THEN CAST(:i AS bigint) END,
                    output_tokens=CASE WHEN owner IS NOT NULL THEN CAST(:o AS bigint) END,cost=:cost,
                    duration=CASE WHEN owner IS NOT NULL THEN CAST(:t AS float) END,failed=CASE WHEN owner IS NOT NULL THEN CAST(:failed AS boolean) END WHERE id=:id""",
                    i=inp,
                    o=out,
                    cost=cost,
                    t=monotonic() - start,
                    failed=failed,
                    id=row["id"],
                )
