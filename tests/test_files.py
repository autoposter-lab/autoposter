from cryptography.fernet import Fernet
from moto import mock_aws

from src.config import settings
from src.files import get, put, storage


def test_private(monkeypatch):
    monkeypatch.setattr(settings, "file_key", Fernet.generate_key().decode())
    with mock_aws():
        storage().create_bucket(Bucket=settings.bucket)
        put("one", b"private")
        assert get("one") == b"private"
        assert (
            b"private" not in storage().get_object(Bucket=settings.bucket, Key="one")["Body"].read()
        )
        assert len(storage().get_bucket_acl(Bucket=settings.bucket)["Grants"]) == 1


async def test_files(db, monkeypatch):
    from io import BytesIO
    from unittest.mock import AsyncMock

    import pytest
    from test_chat import event

    from src.chat import receive
    from src.db import one
    from src.files import available, detect, download, validate_files

    monkeypatch.setattr(settings, "admins", [1])
    monkeypatch.setattr(settings, "file_key", Fernet.generate_key().decode())
    bot = AsyncMock()
    bot.download.return_value = BytesIO(b"notes")
    bot.send_message.return_value.message_id = 15
    with mock_aws():
        storage().create_bucket(Bucket=settings.bucket)
        await receive(bot, event(1, "/start"))
        await receive(
            bot,
            event(1, document={"file_id": "x", "file_unique_id": "x", "file_name": "report.md"}),
        )
        await receive(bot, event(1, "https://example.org"))
        bot.edit_message_text.assert_awaited_once()
        async with db.connect() as c:
            assert not await one(c, "SELECT id FROM jobs")
            d = await one(c, "SELECT * FROM dialogs")
            f = (await available(c, d["id"]))[0]
            assert (await download(c, 1, f["id"]))[0] == b"notes"
            with pytest.raises(ValueError):
                await download(c, 2, f["id"])
            with pytest.raises(ValueError):
                await validate_files(c, d["id"] + 1, {"content": []}, f["id"])
        with pytest.raises(ValueError):
            detect("fake.pdf", b"not a report")


def test_pdf():
    import pymupdf
    import pytest

    from src.files import extract

    with pymupdf.open() as pdf:
        pdf.new_page()
        with pytest.raises(ValueError, match="слоя"):
            extract("scan.pdf", "application/pdf", pdf.tobytes())
        pdf.new_page().insert_text((50, 50), "B-tree")
        assert extract("test.pdf", "application/pdf", pdf.tobytes()) == ["test.pdf, стр. 2: B-tree"]
    with pytest.raises(RuntimeError):
        extract("bad.pdf", "application/pdf", b"%PDF-broken")
    assert extract("file.md", "text/markdown", b"notes") == ["file.md: notes"]
