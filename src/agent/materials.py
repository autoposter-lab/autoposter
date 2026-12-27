"""Чтение выбранного документа по одной странице или части длинного текста."""

import asyncio
from collections.abc import Awaitable, Callable

from pydantic_ai import ModelRetry

CHUNK_SIZE = 8_000


def extract(file: dict, data: bytes, page: int, offset: int) -> str:
    name = file["name"]
    pages = 1
    if file["mime"] == "application/pdf":
        import pymupdf

        with pymupdf.open(stream=data, filetype="pdf") as doc:
            pages = len(doc)
            if page > pages:
                raise ModelRetry(f"{name} содержит страниц: {pages}.")
            name += f", стр. {page} из {pages}"
            text = doc[page - 1].get_text().strip()
            if not text:
                text = "На странице нет текстового слоя. Попросите PDF с текстом."
    else:
        text = data.decode("utf-8-sig")

    if offset and offset >= len(text):
        raise ModelRetry(f"{name} содержит символов: {len(text)}. Укажи меньший offset.")

    end = offset + CHUNK_SIZE
    if end < len(text):
        continuation = f"Далее: page={page}, offset={end}"
    elif page < pages:
        continuation = f"Далее: page={page + 1}, offset=0"
    else:
        continuation = "Конец файла."
    return f"{name}, offset={offset}. {continuation}\n{text[offset:end]}"


def document_tool(
    documents: list[dict], load_material: Callable[[int], Awaitable[bytes]], texts: list[str]
):
    files = {f["id"]: f for f in documents}

    async def read_file(file_id: int, page: int = 1, offset: int = 0) -> str:
        """Прочитай документ по id из documents. Для PDF укажи страницу с 1, offset в символах с 0."""
        file = files.get(file_id)
        if not file:
            raise ModelRetry("Укажи id из documents.")
        if page < 1 or offset < 0 or (page != 1 and file["mime"] != "application/pdf"):
            raise ModelRetry("Первая страница 1, первый offset 0. Страницы есть только в PDF.")
        try:
            data = await load_material(file_id)
            content = await asyncio.to_thread(extract, file, data, page, offset)
        except (OSError, ValueError, RuntimeError):
            return (
                f"{file['name']}: не удалось прочитать. Попросите файл TXT, MD или PDF с текстом."
            )
        texts.append(content)
        return content

    return read_file
