from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, types

from .rich import preview, report


def test_report_sends_two_photos_and_a_pdf_as_multipart():
    bot = Bot("7:fake")
    files: dict[str, types.InputFile] = {}
    blocks = bot.session.prepare_value(report(), bot=bot, files=files, _dumps_json=False)["blocks"]
    assert [b["type"] for b in blocks] == [
        "paragraph",
        "photo",
        "paragraph",
        "photo",
        "paragraph",
        "document",
    ]
    attachments = list(files.values())
    assert [f.filename for f in attachments] == ["a.jpg", "b.jpg", "test.pdf"]
    assert isinstance(attachments[-1], types.BufferedInputFile)
    assert attachments[-1].data.startswith(b"%PDF")


@pytest.mark.parametrize("action", ["cancel", "send"])
async def test_only_confirmed_current_card_sent_once_without_buttons(action):
    bot = AsyncMock(spec=Bot)
    bot.get_chat.return_value = types.Chat(
        id=-15, type="channel", title="Тест", active_usernames=None
    )
    bot.send_rich_message.return_value.message_thread_id = 5
    bot.send_rich_message.return_value.message_id = 6

    def callback(author, card, data):
        return types.Update.model_validate(
            {
                "update_id": 1,
                "callback_query": {
                    "id": "1",
                    "chat_instance": "test",
                    "data": data,
                    "from": {"id": author, "first_name": "Demo", "is_bot": False},
                    "message": {
                        "message_id": card,
                        "chat": {"id": 42, "type": "private"},
                        "date": 1,
                    },
                },
            }
        )

    bot.get_updates.return_value = [
        callback(8, 6, "send"),
        callback(42, 4, "send"),
        callback(42, 6, action),
        callback(42, 6, "send"),
    ]
    await preview(bot, 42, 5, -15)
    calls = bot.send_rich_message.await_args_list
    assert calls[0].kwargs["chat_id"] == 42
    edited = bot.edit_message_text.await_args.kwargs
    assert edited["message_id"] == 6 and edited["reply_markup"]
    if action == "cancel":
        assert len(calls) == 1
    else:
        assert len(calls) == 2
        assert calls[1].kwargs == {"chat_id": -15, "rich_message": edited["rich_message"]}


async def test_reject_public_channel():
    bot = AsyncMock(spec=Bot)
    bot.get_chat.return_value = types.Chat(id=-15, type="channel", username="public")
    with pytest.raises(SystemExit, match="закрытый"):
        await preview(bot, 42, 5, -15)
    bot.send_rich_message.assert_not_awaited()
