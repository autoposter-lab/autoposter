"""Сборка правок агента из блоков текущего поста и новых блоков Tiptap."""

from copy import deepcopy
from typing import Annotated, Literal, NotRequired, TypedDict

from pydantic import BaseModel, Field, StringConstraints
from pydantic_ai import ModelRetry

from ..cards import paragraph, plain
from ..rich import validate, walk
from .search import links

type Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
# Пробелы на границах фрагментов разделяют слова с разным оформлением.
type Fragment = Annotated[str, Field(min_length=1)]


class TextEdit(BaseModel, extra="forbid", strict=True):
    """Номер блока и значения всех его узлов text в порядке чтения."""

    block: int
    texts: list[Fragment] = Field(min_length=1)


class LinkAttrs(TypedDict):
    href: str


class Link(TypedDict):
    type: Literal["link"]
    attrs: LinkAttrs


class Mark(TypedDict):
    type: Literal["bold", "italic", "strike", "underline", "code"]


class TextNode(TypedDict):
    type: Literal["text"]
    text: Fragment
    marks: NotRequired[list[Mark | Link]]


class HardBreak(TypedDict):
    type: Literal["hardBreak"]
    marks: NotRequired[list[Mark | Link]]


class HeadingAttrs(TypedDict):
    level: Annotated[int, Field(ge=1, le=3)]


class TextBlock(TypedDict):
    type: Literal["paragraph", "heading", "codeBlock"]
    attrs: NotRequired[HeadingAttrs]
    content: list[TextNode | HardBreak]


class ListItem(TypedDict):
    type: Literal["listItem"]
    content: list[TextBlock]


class ListAttrs(TypedDict):
    start: int


class ListBlock(TypedDict):
    type: Literal["bulletList", "orderedList"]
    attrs: NotRequired[ListAttrs]
    content: list[ListItem]


type Block = Text | int | TextEdit | TextBlock | ListBlock


class Proposal(BaseModel, extra="forbid", strict=True):
    """Текст для читателей по явной просьбе автора. В text только пояснение автору."""

    blocks: list[Block] = Field(min_length=1)
    text: str = ""

    def preview_text(self) -> str:
        return "\n".join(
            block if isinstance(block, str) else plain(dict(block))
            for block in self.blocks
            if isinstance(block, (str, dict))
        )


def document_links(document: dict | None, known: set[str] | None = None) -> set[str]:
    if not document:
        return set()
    urls = set(links(plain(document), known))
    for node, _ in walk(document):
        for mark in node.get("marks", []):
            if mark["type"] == "link":
                urls.add(mark["attrs"]["href"])
    return urls


def _edit(block: dict, edit: TextEdit) -> dict:
    updated = deepcopy(block)
    nodes = [node for node, _ in walk(updated) if node["type"] == "text"]
    if len(nodes) != len(edit.texts):
        raise ModelRetry(f"Для блока {edit.block} верни все значения text. Всего их {len(nodes)}.")
    for node, value in zip(nodes, edit.texts, strict=True):
        node["text"] = value
    return updated


def _new_block(block: dict) -> dict:
    # В этих случаях Tiptap при открытии поста изменит структуру или уберёт оформление.
    for node, _ in walk(block):
        kind = node["type"]
        children = node.get("content", [])
        if kind == "listItem" and children and children[0]["type"] != "paragraph":
            raise ModelRetry("Начни каждый пункт списка с абзаца.")
        if kind == "codeBlock" and any(child.get("marks") for child in children):
            raise ModelRetry("В блоке кода оставь только текст без оформления.")
        marks = [mark["type"] for mark in node.get("marks", [])]
        if len(set(marks)) != len(marks) or ("code" in marks and len(marks) > 1):
            raise ModelRetry("Не повторяй оформление и не сочетай code с другими стилями.")
    return block


def build_document(blocks: list[Block], original: list[dict]) -> dict:
    content: list[dict] = []
    used = set()
    for block in blocks:
        if isinstance(block, str):
            content.extend(paragraph(block)["content"])
            continue
        if isinstance(block, dict):
            content.append(_new_block(dict(block)))
            continue
        number = block.block if isinstance(block, TextEdit) else block
        if not 1 <= number <= len(original) or number in used:
            raise ModelRetry("Укажи существующие номера блоков без повторов.")
        used.add(number)
        source = original[number - 1]
        content.append(_edit(source, block) if isinstance(block, TextEdit) else source)

    images = {
        i for i, block_data in enumerate(original, 1) if block_data["type"] == "attachmentImage"
    }
    if not images <= used:
        raise ModelRetry("Верни каждый исходный номер иллюстрации ровно один раз.")
    document = {"type": "doc", "content": content}
    try:
        validate(document)
    except ValueError as exc:
        raise ModelRetry(str(exc)) from exc
    if not plain(document).strip():
        raise ModelRetry("Пост должен содержать текст.")
    return document
