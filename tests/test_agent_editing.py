from copy import deepcopy

import pytest
from pydantic import ValidationError
from pydantic_ai import ModelRetry

from src.agent.editing import Proposal, build_document, document_links
from src.cards import paragraph, plain
from src.rich import block

LINK = {"type": "link", "attrs": {"href": "https://example.org/guide"}}
IMAGE = {"type": "attachmentImage", "attrs": {"attachmentId": 15}}


def listing(*parts):
    return {
        "type": "orderedList",
        "attrs": {"start": 3},
        "content": [{"type": "listItem", "content": list(parts)}],
    }


def test_change_one_word_in_nested_list_and_move_image():
    intro = paragraph("См. также")["content"][0]
    detail: dict = {
        "type": "paragraph",
        "content": [
            {"type": "text", "text": "Полезная "},
            {"type": "text", "text": "статья", "marks": [LINK, {"type": "bold"}]},
            {"type": "hardBreak"},
            {"type": "text", "text": "для новичков", "marks": [{"type": "italic"}]},
        ],
    }
    original = [listing(intro, listing(detail)), IMAGE]
    before = deepcopy(original)
    proposal = Proposal.model_validate(
        {"blocks": [2, {"block": 1, "texts": ["См. также", "Полезная ", "книга", "для новичков"]}]}
    )
    document = build_document(proposal.blocks, original)
    expected = deepcopy(detail)
    expected["content"][1]["text"] = "книга"
    assert document["content"] == [IMAGE, listing(intro, listing(expected))]
    assert original == before


def test_new_formatted_blocks_include_visible_and_hidden_links():
    heading = {
        "type": "heading",
        "attrs": {"level": 2},
        "content": [{"type": "text", "text": "Команды"}],
    }
    note = {
        "type": "paragraph",
        "content": [
            {"type": "text", "text": "См. "},
            {"type": "text", "text": "описание", "marks": [LINK, {"type": "underline"}]},
        ],
    }
    code = {"type": "codeBlock", "content": [{"type": "text", "text": "  print(42)"}]}
    proposal = Proposal.model_validate(
        {"blocks": [heading, listing(note), code, "https://example.org/extra"]}
    )
    document = build_document(proposal.blocks, [])
    assert (
        proposal.preview_text()
        == plain(document)
        == ("Команды\nСм. описание\n  print(42)\nhttps://example.org/extra")
    )
    assert document_links(document) == {"https://example.org/guide", "https://example.org/extra"}
    assert block(document["content"][0]) == {"type": "heading", "size": 2, "text": ["Команды"]}
    assert document["content"][1] == listing(note)
    assert block(document["content"][2]) == {"type": "pre", "text": ["  print(42)"]}


@pytest.mark.parametrize(
    "item",
    [
        IMAGE,
        listing(IMAGE),
        {"block": True, "texts": ["Текст"]},
        {"block": 1, "texts": ["Текст"], "attachmentId": 7},
        {"type": "heading", "attrs": {"level": 4}, "content": []},
        {"type": "paragraph", "content": [{"type": "html", "text": "Текст"}]},
    ],
)
def test_invalid_proposal_format(item):
    with pytest.raises(ValidationError):
        Proposal.model_validate({"blocks": ["Текст", item]})


@pytest.mark.parametrize(
    "blocks",
    [
        [{"block": 1, "texts": ["Лишний", "фрагмент"]}, 2],
        [{"block": 1, "texts": ["Новый"]}, 1, 2],
        [{"block": 2, "texts": ["Вместо изображения"]}, 1],
        [{"block": 1, "texts": ["Новый"]}],
        [{"block": 1, "texts": ["  "]}, 2],
        [2, {"type": "paragraph", "content": [{"type": "hardBreak"}]}],
    ],
)
def test_invalid_update_rejected_without_changing_original(blocks):
    original = [*paragraph("Текст")["content"], IMAGE]
    before = deepcopy(original)
    proposal = Proposal.model_validate({"blocks": blocks})
    with pytest.raises(ModelRetry):
        build_document(proposal.blocks, original)
    assert original == before


def test_unsafe_href_requires_correction():
    post = paragraph("Пример")
    post["content"][0]["content"][0]["marks"] = [
        {"type": "link", "attrs": {"href": "javascript:alert(1)"}}
    ]
    proposal = Proposal.model_validate({"blocks": post["content"]})
    with pytest.raises(ModelRetry, match="HTTP"):
        build_document(proposal.blocks, [])


@pytest.mark.parametrize(
    "item",
    [
        listing({"type": "codeBlock", "content": [{"type": "text", "text": "x"}]}),
        {"type": "codeBlock", "content": [{"type": "text", "text": "x", "marks": [LINK]}]},
        {
            "type": "paragraph",
            "content": [{"type": "text", "text": "x", "marks": [LINK, {"type": "code"}]}],
        },
    ],
)
def test_incompatible_editor_formatting_requires_correction(item):
    proposal = Proposal.model_validate({"blocks": [item]})
    with pytest.raises(ModelRetry):
        build_document(proposal.blocks, [])
