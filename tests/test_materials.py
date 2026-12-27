from unittest.mock import AsyncMock

import pymupdf
import pytest
from pydantic_ai import ModelRetry

from src.agent.materials import CHUNK_SIZE, document_tool

NOTES = {"id": 7, "name": "notes.md", "mime": "text/markdown"}
REPORT = {"id": 12, "name": "report.pdf", "mime": "application/pdf"}


async def test_read_requested_chunk():
    text = "Я" * CHUNK_SIZE + "Итог"
    load = AsyncMock(return_value=text.encode("utf-8-sig"))
    texts = []
    read = document_tool([NOTES, REPORT], load, texts)
    load.assert_not_awaited()

    first = await read(7)
    load.assert_awaited_once_with(7)
    assert first == f"notes.md, offset=0. Далее: page=1, offset={CHUNK_SIZE}\n{text[:CHUNK_SIZE]}"
    assert texts == [first]
    last = await read(7, offset=CHUNK_SIZE)
    assert last == f"notes.md, offset={CHUNK_SIZE}. Конец файла.\nИтог"
    assert texts == [first, last]


async def test_pdf_pages():
    with pymupdf.open() as pdf:
        pdf.new_page()
        pdf.new_page().insert_text((50, 50), "B-tree")
        load = AsyncMock(return_value=pdf.tobytes())
    read = document_tool([REPORT], load, [])
    scan = await read(12)
    assert "нет текстового слоя" in scan
    assert "Далее: page=2, offset=0" in scan
    assert "B-tree" not in scan
    assert await read(12, page=2) == "report.pdf, стр. 2 из 2, offset=0. Конец файла.\nB-tree"
    with pytest.raises(ModelRetry):
        await read(12, page=3)


async def test_invalid_file_and_position():
    load = AsyncMock(return_value=b"abc")
    read = document_tool([NOTES], load, [])
    for args in [(8,), (7, 0), (7, 2), (7, 1, -1)]:
        with pytest.raises(ModelRetry):
            await read(*args)
    load.assert_not_awaited()
    with pytest.raises(ModelRetry):
        await read(7, offset=3)


async def test_failed_file_does_not_block_others():
    load = AsyncMock(side_effect=[b"%PDF-broken", ValueError("unavailable"), b"notes"])
    texts = []
    read = document_tool([REPORT, NOTES], load, texts)
    for _ in range(2):
        assert "report.pdf: не удалось прочитать" in await read(12)
    assert not texts
    assert "notes" in await read(7)
