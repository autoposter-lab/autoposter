import json
from pathlib import Path

import pytest

from .export import compare, text

DATA = json.loads(Path(__file__).with_name("example.json").read_text(encoding="utf-8"))


def test_example_export(capsys):
    compare(DATA, -1000000000015, {1, 2, 3})
    result = capsys.readouterr().out
    assert "фото, символов 0" in result
    assert "['paragraph', 'photo', 'paragraph', 'photo', 'file'], символов 10" in result
    assert text(DATA["messages"][2]["rich_message"]["blocks"]) == "РостТест B"
    assert "Тест" not in result


def test_report_missing_messages_or_wrong_channel():
    with pytest.raises(SystemExit, match="Отсутствуют сообщения"):
        compare(DATA, -1000000000015, {4})
    with pytest.raises(SystemExit, match="Номер канала"):
        compare(DATA, -1000000000016, {1})
    with pytest.raises(SystemExit, match="одного канала"):
        compare({"chats": {}}, -1000000000015, {1})
