from src.cards import paragraph, plain


def test_text():
    assert plain(paragraph("Текст\nещё")) == "Текст\nещё"


async def test_stale(db):
    import pytest

    from src.cards import save
    from src.db import run
    from src.dialogs import dialog

    async with db.begin() as c:
        await run(c, "INSERT INTO users(id) VALUES(5)")
        d = await dialog(c, 5, 0)
        first = await save(c, d, 0, paragraph("Первый"))
        second = await save(c, first, 1, paragraph("Второй"))
        with pytest.raises(ValueError):
            await save(c, first, 1, paragraph("Поздний"))
        await save(c, second, 2, None)
        with pytest.raises(ValueError):
            await save(c, second, 2, paragraph("Удалённый"))


async def test_published_card(db):
    from unittest.mock import AsyncMock

    from src.cards import card, save
    from src.db import one, run
    from src.dialogs import dialog

    bot = AsyncMock()
    bot.send_message.return_value.message_id = 2
    async with db.begin() as c:
        await run(c, "INSERT INTO users(id) VALUES(9)")
        d = await save(c, await dialog(c, 9, 0), 0, paragraph("текст"))
        await one(
            c,
            """INSERT INTO releases(dialog,version,channel,state,message_id,document)
            SELECT id,version,-1001234567890,'sent',23,document FROM dialogs RETURNING id""",
        )
        await card(c, bot, d)
        assert bot.send_message.call_args.kwargs["reply_markup"] is None
        assert "/23" in bot.send_message.call_args.args[1]
