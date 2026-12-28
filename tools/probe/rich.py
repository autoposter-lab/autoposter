import argparse
import asyncio
from io import BytesIO

from aiogram import Bot, types
from PIL import Image, ImageDraw

from .common import live_bot, updates


def report(title: str = "Тест A. Рост") -> types.InputRichMessage:
    def chart(name: str, values: list[int], color: str) -> types.InputRichBlockPhoto:
        image = Image.new("RGB", (480, 240), "white")
        draw = ImageDraw.Draw(image)
        for i, value in enumerate(values):
            x = 40 + i * 110
            draw.rectangle((x, 220 - value, x + 70, 220), fill=color)
        data = BytesIO()
        image.save(data, format="JPEG")
        file = types.BufferedInputFile(data.getvalue(), filename=name)
        return types.InputRichBlockPhoto(photo=types.InputMediaPhoto(media=file))

    sheet = Image.new("RGB", (600, 300), "white")
    ImageDraw.Draw(sheet).multiline_text(
        (32, 32), "Test data\nA: 40 80 120 160\nB: 160 120 80 40", fill="black", font_size=26
    )
    pdf = BytesIO()
    sheet.save(pdf, format="PDF")
    document = types.BufferedInputFile(pdf.getvalue(), filename="test.pdf")
    return types.InputRichMessage(
        blocks=[
            types.InputRichBlockParagraph(text=title),
            chart("a.jpg", [40, 80, 120, 160], "#1166cc"),
            types.InputRichBlockParagraph(text="Тест B. Спад"),
            chart("b.jpg", [160, 120, 80, 40], "#cc4400"),
            types.InputRichBlockParagraph(text="Значения в файле."),
            types.InputRichBlockDocument(document=types.InputMediaDocument(media=document)),
        ]
    )


async def preview(bot: Bot, author: int, thread: int, channel: int) -> None:
    target = await bot.get_chat(channel)
    if (
        target.type != "channel"
        or target.id != channel
        or target.username
        or target.active_usernames
    ):
        raise SystemExit("Нужен закрытый тестовый канал.")

    await bot.send_message(
        chat_id=author,
        message_thread_id=thread,
        text=f"Проверьте пост ниже. Отправить его в «{target.title}» ({channel})?",
    )
    content = report()
    card = await bot.send_rich_message(
        chat_id=author, message_thread_id=thread, rich_message=content
    )
    if card.message_thread_id != thread:
        raise SystemExit("Предпросмотр оказался вне выбранной темы.")
    buttons = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [
                types.InlineKeyboardButton(text="Опубликовать", callback_data="send"),
                types.InlineKeyboardButton(text="Отмена", callback_data="cancel"),
            ]
        ]
    )
    # Адресат и кнопки относятся только к карточке в чате.
    content = report("Тест A. Рост с 40 до 160")
    await bot.edit_message_text(
        chat_id=author, message_id=card.message_id, rich_message=content, reply_markup=buttons
    )
    async for event in updates(bot):
        query = event.callback_query
        if not (
            query
            and query.from_user.id == author
            and query.message
            and query.message.chat.id == author
            and query.message.message_id == card.message_id
            and query.data in {"send", "cancel"}
        ):
            continue
        await bot.answer_callback_query(query.id)
        await bot.edit_message_reply_markup(chat_id=author, message_id=card.message_id)
        if query.data == "send":
            sent = await bot.send_rich_message(chat_id=channel, rich_message=content)
            print("chat_id =", sent.chat.id, "message_id =", sent.message_id)
        else:
            print("Отменено.")
        return


async def main() -> None:
    parser = argparse.ArgumentParser(description="Проверить отправку Rich Message.")
    parser.add_argument("--live", required=True, metavar="TEST_BOT_USERNAME")
    parser.add_argument("--author", type=int, required=True)
    parser.add_argument("--thread", type=int, required=True)
    parser.add_argument("--channel", type=int, required=True)
    args = parser.parse_args()
    if args.author <= 0 or args.thread <= 0 or args.channel >= 0:
        parser.error("Номера автора и темы положительные, номер канала отрицательный.")
    async with live_bot(args.live) as bot:
        await preview(bot, args.author, args.thread, args.channel)


if __name__ == "__main__":
    asyncio.run(main())
