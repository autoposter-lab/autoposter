"""Поддерживаемые узлы Tiptap и подготовка одного Rich Message для Telegram."""

from urllib.parse import urlsplit

from aiogram.types import InputRichMessage

from .files import attachment

BLOCKS = {"paragraph", "heading", "codeBlock", "bulletList", "orderedList"}
INLINE = {"text", "hardBreak"}
CHILDREN = {
    "doc": BLOCKS | {"attachmentImage"},
    "bulletList": {"listItem"},
    "orderedList": {"listItem"},
    "listItem": BLOCKS,
    "paragraph": INLINE,
    "heading": INLINE,
    "codeBlock": {"text"},
    "text": set(),
    "hardBreak": set(),
    "attachmentImage": set(),
}
MARKS = {"bold", "italic", "strike", "underline", "code", "link"}
INVALID = "Проверьте структуру и форматирование поста."


def walk(node, depth=0):
    yield node, depth
    for child in node.get("content", []):
        yield from walk(child, depth + 1)


def validate(document: dict) -> None:
    """Сохранение допускает превышение лимитов Telegram, чтобы автор мог исправить пост."""
    try:
        if document["type"] != "doc":
            raise ValueError(INVALID)
        for node, _ in walk(document):
            kind = node["type"]
            children = node.get("content", [])
            attrs = node.get("attrs", {})
            marks = node.get("marks", [])
            if (
                not isinstance(children, list)
                or not isinstance(attrs, dict)
                or not isinstance(marks, list)
            ):
                raise TypeError(INVALID)
            if any(child["type"] not in CHILDREN[kind] for child in children):
                raise ValueError(INVALID)
            if kind in {"doc", "orderedList", "bulletList", "listItem"} and not children:
                raise ValueError(INVALID)
            if kind == "text":
                if not isinstance(node["text"], str) or not node["text"]:
                    raise ValueError(INVALID)
            elif kind != "hardBreak" and marks:
                raise ValueError(INVALID)
            if kind == "heading" and attrs["level"] not in (1, 2, 3):
                raise ValueError(INVALID)
            if kind == "attachmentImage" and type(attrs["attachmentId"]) is not int:
                raise ValueError(INVALID)
            if kind == "orderedList" and type(attrs.get("start", 1)) is not int:
                raise ValueError(INVALID)
            for mark in marks:
                if mark["type"] not in MARKS:
                    raise ValueError(INVALID)
                if mark["type"] == "link":
                    url = urlsplit(mark["attrs"]["href"])
                    if url.scheme not in {"https", "http"} or not url.hostname:
                        raise ValueError("Разрешены только ссылки HTTP и HTTPS.")
    except (KeyError, AttributeError, TypeError, RecursionError) as exc:
        raise ValueError(INVALID) from exc


def check_limits(document: dict, attachment_id: int | None):
    # В лимит блоков входят пункты списков, а в глубину также входит форматирование.
    blocks = files = int(attachment_id is not None)
    length = nesting = 0
    for node, depth in walk(document):
        kind = node["type"]
        if kind in INLINE:
            length += len(node["text"]) if kind == "text" else 1
            depth += len(node.get("marks", [])) - 1
        elif kind != "doc":
            blocks += 1
            files += int(kind == "attachmentImage")
        nesting = max(nesting, depth)
    reason = None
    if length > 32768:
        reason = "Сократите текст до 32 768 символов."
    elif blocks > 500:
        reason = "Оставьте до 500 блоков с учётом пунктов списков."
    elif nesting > 16:
        reason = "Уменьшите вложенность блоков и оформления до 16 уровней."
    elif files > 50:
        reason = "Оставьте до 50 вложений вместе с документом."
    if reason:
        raise ValueError(f"Пост не помещается в одно сообщение. Черновик сохранён. {reason}")


def inline(node):
    if node["type"] == "hardBreak":
        return "\n"
    text = node["text"]
    for mark in reversed(node.get("marks", [])):
        kind = mark["type"]
        if kind == "link":
            text = {"type": "url", "url": mark["attrs"]["href"], "text": text}
        else:
            text = {"type": "strikethrough" if kind == "strike" else kind, "text": text}
    return text


def block(node):
    kind = node["type"]
    children = node.get("content", [])
    attrs = node.get("attrs", {})
    if kind in {"bulletList", "orderedList"}:
        items = []
        for i, child in enumerate(children, attrs.get("start", 1) if kind == "orderedList" else 1):
            item: dict = {"blocks": [block(part) for part in child["content"]]}
            if kind == "orderedList":
                item.update(type="1", value=i)
            items.append(item)
        return {"type": "list", "items": items}
    text = [inline(part) for part in children] or [""]
    if kind == "heading":
        return {"type": "heading", "size": attrs["level"], "text": text}
    if kind == "codeBlock":
        return {"type": "pre", "text": text}
    return {"type": "paragraph", "text": text}


async def render(c, d) -> InputRichMessage:
    document = d["document"]
    if not document:
        raise ValueError("Сначала сохраните пост.")
    validate(document)
    check_limits(document, d["attachment_id"])
    blocks = []
    for node in document["content"]:
        if node["type"] == "attachmentImage":
            file = await attachment(c, d["id"], node["attrs"]["attachmentId"], image=True)
            blocks.append({"type": "photo", "photo": {"type": "photo", "media": file}})
        else:
            blocks.append(block(node))
    if d["attachment_id"] is not None:
        file = await attachment(c, d["id"], d["attachment_id"], image=False)
        blocks.append({"type": "document", "document": {"type": "document", "media": file}})
    return InputRichMessage.model_validate({"blocks": blocks})
