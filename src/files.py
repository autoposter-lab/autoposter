import asyncio
import io
import secrets
from pathlib import Path

import boto3
from aiogram.exceptions import AiogramError
from aiogram.types import BufferedInputFile
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from cryptography.fernet import Fernet, InvalidToken
from PIL import Image

from .config import settings
from .db import engine, one, rows, run


def storage():
    return boto3.client(
        "s3",
        endpoint_url=settings.endpoint or None,
        aws_access_key_id=settings.s3_user,
        aws_secret_access_key=settings.s3_secret,
        region_name="us-east-1",
        config=Config(connect_timeout=4, read_timeout=10, retries={"max_attempts": 1}),
    )


def put(key, data):
    encrypted = Fernet(settings.file_key).encrypt(data)
    storage().put_object(Bucket=settings.bucket, Key=key, Body=encrypted)


def get(key):
    body = storage().get_object(Bucket=settings.bucket, Key=key)["Body"]
    return Fernet(settings.file_key).decrypt(body.read())


async def remove_files(c, owner):
    files = await rows(
        c,
        """SELECT object_key FROM materials JOIN dialogs ON dialog=dialogs.id
        WHERE owner=:o AND object_key IS NOT NULL""",
        o=owner,
    )
    for f in files:
        await asyncio.to_thread(
            storage().delete_object, Bucket=settings.bucket, Key=f["object_key"]
        )


def detect(name, data):
    ext = Path(name).suffix.lower()
    if not data or len(data) > settings.file_limit:
        raise ValueError("Пустой или слишком большой файл.")
    if ext in (".txt", ".md") and b"\x00" not in data:
        data.decode("utf-8-sig")
        return "text/plain" if ext == ".txt" else "text/markdown"
    if ext == ".pdf" and data.startswith(b"%PDF-"):
        import pymupdf

        with pymupdf.open(stream=data, filetype="pdf") as doc:
            if not doc.is_pdf or doc.needs_pass:
                raise ValueError("Нужен PDF без пароля.")
        return "application/pdf"
    if ext in (".png", ".jpg", ".jpeg", ".webp"):
        with Image.open(io.BytesIO(data)) as img:
            if (
                img.width * img.height <= 25_000_000
                and img.format
                == {".jpg": "JPEG", ".jpeg": "JPEG", ".webp": "WEBP", ".png": "PNG"}[ext]
            ):
                mime = img.get_format_mimetype()
                img.verify()
                return mime
    raise ValueError("Неподдерживаемый тип файла.")


async def store_file(c, bot, d, message):
    file = message.document or message.photo[-1]
    name = Path(getattr(file, "file_name", None) or "Фото.jpg").name
    if (file.file_size or 0) > settings.file_limit:
        raise ValueError(f"{name} превышает лимит {settings.file_limit} байт.")
    try:
        stream = await bot.download(file)
        data = stream.read(settings.file_limit + 1)
        mime = await asyncio.to_thread(detect, name, data)
    except (
        AiogramError,
        OSError,
        ValueError,
        RuntimeError,
        Image.DecompressionBombError,
        SyntaxError,
    ):
        raise ValueError(
            f"Не удалось прочитать {name}. Проверьте размер и формат (TXT, MD, PDF, JPEG, PNG, WebP)."
        ) from None
    key = secrets.token_hex(24)
    try:
        await asyncio.to_thread(put, key, data)
    except (BotoCoreError, ClientError, OSError, ValueError):
        raise ValueError(f"Не удалось сохранить {name}. Повторите загрузку.") from None
    await run(
        c,
        "INSERT INTO materials(dialog,name,mime,object_key) VALUES(:d,:n,:m,:k)",
        d=d["id"],
        n=name,
        m=mime,
        k=key,
    )


async def available(c, dialog_id):
    return [
        dict(r)
        for r in await rows(
            c,
            """SELECT id,name,mime LIKE 'image/%' AS image FROM materials
        WHERE dialog=:d AND object_key IS NOT NULL ORDER BY id""",
            d=dialog_id,
        )
    ]


async def validate_files(c, dialog_id, document, attachment_id):
    files = {f["id"]: f["image"] for f in await available(c, dialog_id)}
    for node in document["content"]:
        if node["type"] == "attachmentImage" and not files.get(
            node.get("attrs", {}).get("attachmentId")
        ):
            raise ValueError("Выберите изображение из этой темы.")
    if attachment_id is not None and files.get(attachment_id) is not False:
        raise ValueError("Выберите документ из этой темы.")


async def read_file(f):
    if not f:
        raise ValueError("Файл недоступен. Замените или уберите вложение.")
    try:
        return await asyncio.to_thread(get, f["object_key"])
    except (BotoCoreError, ClientError, OSError, ValueError, InvalidToken):
        raise ValueError(f"Файл {f['name']} недоступен. Замените или уберите вложение.") from None


async def download(c, owner, file_id):
    f = await one(
        c,
        """SELECT m.* FROM materials m JOIN dialogs d ON d.id=m.dialog
        WHERE d.owner=:o AND m.id=:i AND object_key IS NOT NULL""",
        o=owner,
        i=file_id,
    )
    return await read_file(f), f["mime"]


async def attachment(c, dialog_id, file_id, image):
    f = await one(
        c,
        """SELECT * FROM materials WHERE dialog=:d AND id=:i
        AND object_key IS NOT NULL AND (mime LIKE 'image/%')=:image""",
        d=dialog_id,
        i=file_id,
        image=image,
    )
    return BufferedInputFile(await read_file(f), filename=f["name"])


def extract(name, mime, data):
    if mime != "application/pdf":
        return [f"{name}: {data.decode('utf-8-sig')}"]
    import pymupdf

    with pymupdf.open(stream=data, filetype="pdf") as doc:
        pages = []
        for i, page in enumerate(doc, 1):
            text = page.get_text().strip()
            if text:
                pages.append(f"{name}, стр. {i}: {text}")
        if not pages:
            raise ValueError(f"{name}: нет текстового слоя. Пришлите PDF с текстом.")
        return pages


async def materials(owner, dialog_id, cutoff):
    async with engine.connect() as c:
        files = await rows(
            c,
            """SELECT m.* FROM materials m JOIN dialogs d ON m.dialog=d.id
            JOIN users u ON d.owner=u.id WHERE d.id=:d AND d.owner=:o AND m.id<=:limit
            AND u.active AND u.started AND m.object_key IS NOT NULL ORDER BY m.id""",
            d=dialog_id,
            o=owner,
            limit=cutoff,
        )
    texts, images = [], []
    for f in files:
        try:
            data = await read_file(f)
            if f["mime"].startswith("image/"):
                images.append((f["name"], f["mime"], data))
            else:
                texts.extend(await asyncio.to_thread(extract, f["name"], f["mime"], data))
        except (OSError, ValueError, RuntimeError):
            texts.append(f"{f['name']}: не удалось прочитать. Попросите файл с текстовым слоем.")
    return texts, images
