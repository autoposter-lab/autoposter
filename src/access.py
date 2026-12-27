import secrets
from time import time

from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    KeyboardButtonRequestUsers,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

from .config import settings
from .db import one, run


async def participant(c, owner):
    if owner in settings.admins:
        await run(c, "INSERT INTO users(id) VALUES (:id) ON CONFLICT DO NOTHING", id=owner)
    return await one(c, "SELECT * FROM users WHERE id=:id AND active FOR UPDATE", id=owner)


async def admin(c, bot, user, message, action):
    owner = user["id"]
    if owner not in settings.admins:
        await bot.send_message(owner, "Нет доступа")
        return
    if action == "/grant_access":
        request = secrets.randbelow(2**31)
        await run(
            c,
            "UPDATE users SET action=:action, request=:r, target=NULL WHERE id=:id",
            action=action,
            r=request,
            id=owner,
        )
        button = KeyboardButton(
            text="Выбрать пользователя",
            request_users=KeyboardButtonRequestUsers(
                request_id=request, user_is_bot=False, max_quantity=1
            ),
        )
        await bot.send_message(
            owner,
            "Кому выдать доступ?",
            reply_markup=ReplyKeyboardMarkup(
                keyboard=[[button]], one_time_keyboard=True, resize_keyboard=True
            ),
        )
    elif message.users_shared:
        shared = message.users_shared
        if shared.request_id != user["request"] or len(shared.users) != 1 or user["target"]:
            return
        target = shared.users[0].user_id
        await run(c, "UPDATE users SET target=:target WHERE id=:id", target=target, id=owner)
        await bot.send_message(
            owner, f"Выбран пользователь {target}", reply_markup=ReplyKeyboardRemove()
        )
        confirm = InlineKeyboardButton(
            text="Подтвердить", callback_data=f"access:{shared.request_id}"
        )
        await bot.send_message(
            owner, "Выдать доступ?", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[confirm]])
        )
    elif action == f"access:{user['request']}" and user["target"]:
        await run(
            c,
            """INSERT INTO users(id,valid_after) VALUES (:id,:now)
            ON CONFLICT (id) DO UPDATE SET active=true, valid_after=:now WHERE NOT users.active""",
            id=user["target"],
            now=int(time()),
        )
        await run(c, "UPDATE users SET action=NULL,request=NULL,target=NULL WHERE id=:id", id=owner)
        await bot.send_message(owner, "Доступ выдан")
