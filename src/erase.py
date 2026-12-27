"""Удаление по проверенному обращению после отзыва доступа."""

import argparse
import asyncio

from .access import erase
from .db import engine, one


async def remove(owner):
    async with engine.begin() as c:
        if not await one(c, "SELECT id FROM users WHERE id=:o AND NOT active FOR UPDATE", o=owner):
            raise SystemExit("Нет такого участника с отозванным доступом.")
        await erase(c, owner)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirmed-owner", type=int, required=True)
    asyncio.run(remove(parser.parse_args().confirmed_owner))
