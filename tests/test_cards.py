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
