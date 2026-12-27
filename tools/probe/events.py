import argparse
import asyncio

from aiogram import Bot, types

from .common import live_bot, updates


def observation(event: types.Update, channel: int) -> str | None:
    msg = event.channel_post or event.edited_channel_post
    if not msg or msg.chat.id != channel:
        return None
    kind = "edited_channel_post" if event.edited_channel_post else "channel_post"
    return (
        f"{kind} message_id={msg.message_id} edit_date={msg.edit_date} "
        f"photo={bool(msg.photo)} caption={bool(msg.caption)} rich={bool(msg.rich_message)}"
    )


async def observe(bot: Bot, channel: int) -> None:
    async for event in updates(bot):
        line = observation(event, channel)
        if line:
            print(line, flush=True)


async def main() -> None:
    parser = argparse.ArgumentParser(description="Смотреть события тестового канала до Ctrl+C.")
    parser.add_argument("--live", required=True, metavar="TEST_BOT_USERNAME")
    parser.add_argument("--channel", type=int, required=True)
    args = parser.parse_args()
    async with live_bot(args.live) as bot:
        await observe(bot, args.channel)


if __name__ == "__main__":
    asyncio.run(main())
