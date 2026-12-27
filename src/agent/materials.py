"""Чтение выбранного документа по одной странице или части длинного текста."""

import asyncio
from collections.abc import Awaitable, Callable

from pydantic_ai import ModelRetry

from ..files import decode_text
from .search import links

CHUNK_SIZE = 8_000


def extract(file: dict, data: bytes, page: int, offset: int, length: int) -> str:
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
        text = decode_text(data)

    if offset and offset >= len(text):
        raise ModelRetry(f"{name} содержит символов: {len(text)}. Укажи меньший offset.")

    end = offset + length
    if end < len(text):
        continuation = f"Далее: page={page}, offset={end}"
    elif page < pages:
        continuation = f"Далее: page={page + 1}, offset=0"
    else:
        continuation = "Конец файла."
    return f"{name}, offset={offset}. {continuation}\n{text[offset:end]}"


def document_tool(
    documents: list[dict],
    load_material: Callable[[int], Awaitable[bytes]],
    material_links: set[str],
):
    files = {f["id"]: f for f in documents}

    # Объект зашифрован целиком. Для продолжения держим последний файл до конца задания.
    cached_id: int | None = None
    data = b""

    async def read_file(
        file_id: int, page: int = 1, offset: int = 0, length: int = CHUNK_SIZE
    ) -> str:
        """Прочитай файл из documents. page для PDF с 1, offset с 0, length до 64000 символов."""
        nonlocal cached_id, data
        file = files.get(file_id)
        if not file:
            raise ModelRetry("Укажи id из documents.")
        if not 1 <= length <= 64_000:
            raise ModelRetry("Укажи length от 1 до 64000 символов.")
        if page < 1 or offset < 0 or (page != 1 and file["mime"] != "application/pdf"):
            raise ModelRetry("Первая страница 1, первый offset 0. Страницы есть только в PDF.")
        try:
            if cached_id != file_id:
                data = await load_material(file_id)
                cached_id = file_id
            content = await asyncio.to_thread(extract, file, data, page, offset, length)
        except (OSError, ValueError, RuntimeError):
            cached_id = None
            return (
                f"{file['name']}: не удалось прочитать. Попросите файл TXT, MD или PDF с текстом."
            )
        material_links.update(links(content))
        return content

    return read_file
