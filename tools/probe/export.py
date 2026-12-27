import argparse
import json
from pathlib import Path


def text(value: object) -> str:
    if isinstance(value, dict):
        return text(value.get("text"))
    if isinstance(value, list):
        return "".join(map(text, value))
    return value if isinstance(value, str) else ""


def describe(message: dict) -> str:
    if "rich_message" in message:
        blocks = message["rich_message"]["blocks"]
        kinds = [block["type"] for block in blocks]
        size = sum(len(text(block)) for block in blocks)
        return f"rich_message {kinds}, символов {size}"
    size = len(text(message))
    kind = "фото" if "photo" in message else message["type"]
    return f"{kind}, символов {size}"


def compare(data: dict, channel: int, expected: set[int]) -> None:
    if data.get("type") not in {"public_channel", "private_channel"}:
        raise SystemExit("Нужна выгрузка одного канала.")
    channel_id = int(data["id"])
    if not 1 <= channel_id <= 997852516352 or channel != -1000000000000 - channel_id:
        raise SystemExit("Номер канала не совпал.")
    missing = expected.copy()
    for msg in data["messages"]:
        missing.discard(msg["id"])
        print(
            msg["id"], describe(msg), sorted(msg), "edited_unixtime =", msg.get("edited_unixtime")
        )
    if missing:
        raise SystemExit(f"Отсутствуют сообщения {sorted(missing)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Сверить result.json с номерами из Bot API.")
    parser.add_argument("file", type=Path)
    parser.add_argument("--channel", type=int, required=True)
    parser.add_argument("--messages", type=int, nargs="+", required=True)
    args = parser.parse_args()
    compare(json.loads(args.file.read_text(encoding="utf-8")), args.channel, set(args.messages))
