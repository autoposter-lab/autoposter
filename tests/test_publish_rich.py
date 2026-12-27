from unittest.mock import AsyncMock

import pytest

from src.cards import paragraph
from src.publishing import preview
from src.rich import render, validate


def draft(document):
    return {"id": 1, "document": document, "attachment_id": None, "owner": 42, "thread": 5}


async def test_text_length_and_emoji():
    await render(None, draft(paragraph("🙂" * 32768)))
    too_long = paragraph("🙂" * 32769)
    validate(too_long)
    bot = AsyncMock()
    with pytest.raises(ValueError, match="32 768"):
        await preview(None, bot, draft(too_long))
    bot.send_rich_message.assert_not_awaited()


async def test_tiptap_line_break_with_marks():
    document = paragraph("Введение")
    document["content"][0]["content"].append({"type": "hardBreak", "marks": [{"type": "bold"}]})
    result = await render(None, draft(document))
    assert result.blocks[0].text == ["Введение", "\n"]


def listing(content):
    return {"type": "orderedList", "content": [{"type": "listItem", "content": content}]}


async def test_block_limit_counts_list_items():
    document = paragraph("Текст")
    document["content"] = [listing(document["content"])] + document["content"] * 497
    await render(None, draft(document))
    document["content"].append({"type": "paragraph"})
    with pytest.raises(ValueError, match="500"):
        await render(None, draft(document))


async def test_nesting_includes_marks():
    document = paragraph("Ссылка")
    marks = [{"type": "link", "attrs": {"href": "https://example.org"}}]
    document["content"][0]["content"][0]["marks"] = marks
    for _ in range(7):
        document["content"] = [listing(document["content"])]
    await render(None, draft(document))
    marks.append({"type": "italic"})
    with pytest.raises(ValueError, match="16 уровней"):
        await render(None, draft(document))


@pytest.mark.parametrize(
    "node",
    [
        {"type": "html"},
        {"type": "text", "text": "без абзаца"},
        {
            "type": "paragraph",
            "content": [
                {
                    "type": "text",
                    "text": "x",
                    "marks": [{"type": "link", "attrs": {"href": "javascript:test()"}}],
                }
            ],
        },
    ],
)
def test_bad_structure(node):
    with pytest.raises(ValueError):
        validate({"type": "doc", "content": [node]})


async def test_document_uses_one_of_fifty_slots(monkeypatch):
    from aiogram.types import BufferedInputFile

    attachment = AsyncMock(return_value=BufferedInputFile(b"test", filename="test"))
    monkeypatch.setattr("src.rich.attachment", attachment)
    doc = paragraph("Тест")
    doc["content"].extend(
        {"type": "attachmentImage", "attrs": {"attachmentId": i}} for i in range(1, 50)
    )
    d = draft(doc)
    d["attachment_id"] = 60
    result = await render(None, d)
    assert result.blocks and len(result.blocks) == 51 and result.blocks[-1].type == "document"
    doc["content"].append({"type": "attachmentImage", "attrs": {"attachmentId": 50}})
    with pytest.raises(ValueError, match="50 вложений"):
        await render(None, d)
    assert len(d["document"]["content"]) == 51 and d["attachment_id"] == 60
    assert attachment.await_count == 50
