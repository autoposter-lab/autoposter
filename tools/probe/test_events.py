from aiogram.types import Update

from .events import observation


def test_caption_edit_retains_message_id_and_unix_time_without_text():
    payload = {
        "message_id": 7,
        "chat": {"type": "channel", "id": -15, "title": "demo"},
        "date": 1700000000,
        "photo": [{"file_id": "f", "file_unique_id": "u", "height": 6, "width": 6}],
        "caption": "Тест",
    }
    post = Update.model_validate({"update_id": 1, "channel_post": payload})
    edit = Update.model_validate(
        {
            "update_id": 2,
            "edited_channel_post": {**payload, "edit_date": 1700000020, "caption": "Тест 2"},
        }
    )
    assert observation(post, -16) is None
    assert (
        observation(post, -15)
        == "channel_post message_id=7 edit_date=None photo=True caption=True rich=False"
    )
    assert (
        observation(edit, -15)
        == "edited_channel_post message_id=7 edit_date=1700000020 photo=True caption=True rich=False"
    )
