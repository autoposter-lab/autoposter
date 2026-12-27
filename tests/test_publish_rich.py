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
