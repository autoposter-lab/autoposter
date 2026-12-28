"""Разметка сообщений и подписей Telegram для редактора и материалов чата."""

from itertools import pairwise
from urllib.parse import urlsplit

from aiogram.utils.text_decorations import add_surrogates, remove_surrogates

STYLES = {
    "bold": "bold",
    "italic": "italic",
    "underline": "underline",
    "strikethrough": "strike",
    "code": "code",
    "pre": "code",
}


def _url(entity, text):
    if entity.type == "url":
        value = entity.extract_from(text)
    elif entity.type == "text_link" and entity.url:
        value = entity.url
    else:
        return None
    try:
        parts = urlsplit(value)
        if entity.type == "url" and not parts.scheme:
            value = "https://" + value
            parts = urlsplit(value)
        if parts.scheme in {"http", "https"} and parts.hostname:
            return value
    except ValueError:
        pass
    return None


def manual_document(text, entities, skip=0):
    # Telegram отсчитывает смещения от начала сообщения в единицах UTF-16, включая /post.
    data = add_surrogates(text)
    edges = {skip, len(data) // 2}
    spans = []
    for entity in entities:
        start = max(skip, entity.offset)
        end = entity.offset + entity.length
        if end <= start:
            continue
        if entity.type in STYLES:
            mark: dict = {"type": STYLES[entity.type]}
        elif url := _url(entity, text):
            mark = {"type": "link", "attrs": {"href": url}}
        else:
            continue
        edges.update((start, end))
        spans.append((start, end, mark))

    paragraphs: list[list[dict]] = [[]]
    for left, right in pairwise(sorted(edges)):
        marks = [mark for start, end, mark in spans if start <= left < end]
        fragment = remove_surrogates(data[left * 2 : right * 2])
        for i, line in enumerate(fragment.split("\n")):
            if i:
                paragraphs.append([])
            if line:
                node: dict = {"type": "text", "text": line}
                if marks:
                    node["marks"] = marks
                paragraphs[-1].append(node)
    return {
        "type": "doc",
        "content": [{"type": "paragraph", "content": p} for p in paragraphs],
    }


def chat_links(text, entities):
    """Вернуть адреса и признак сообщения, состоящего только из ссылок."""
    from .agent import links

    data = add_surrogates(text)
    urls = []
    rest = []

    def read_plain(fragment):
        # Ищем адреса только вне ссылок Telegram, чтобы не принять подпись за второй URL.
        fallback = links(fragment)
        urls.extend(fallback)
        for url in sorted(fallback, key=len, reverse=True):
            fragment = fragment.replace(url, "")
        rest.append(fragment)

    cursor = 0
    for entity in sorted(entities, key=lambda e: e.offset):
        if url := _url(entity, text):
            read_plain(remove_surrogates(data[cursor : entity.offset * 2]))
            urls.append(url)
            cursor = (entity.offset + entity.length) * 2
    read_plain(remove_surrogates(data[cursor:]))

    only_links = bool(urls) and not "".join(rest).strip(" \t\r\n.,;:!?()[]{}<>«»")
    return list(dict.fromkeys(urls)), only_links
