import asyncio

from .queue import worker

if __name__ == "__main__":
    asyncio.run(worker())
