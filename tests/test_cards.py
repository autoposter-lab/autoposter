from src.cards import plain, paragraph


def test_text():
    assert plain(paragraph("Текст\nещё")) == "Текст\nещё"
