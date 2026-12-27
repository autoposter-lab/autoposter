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
from .db import one, run, rows


async def participant(c, owner):
    if owner in settings.admins:
        await run(c, "INSERT INTO users(id) VALUES (:id) ON CONFLICT DO NOTHING", id=owner)
    return await one(c, "SELECT * FROM users WHERE id=:id AND active FOR UPDATE", id=owner)


async def admin(c, bot, user, message, action):
    owner = user["id"]
    if owner not in settings.admins:
        await bot.send_message(owner, "Нет доступа")
        return
    if action == "/users":
        await summary(c, bot, owner)
        return
    if action in ("/grant_access", "/revoke_access"):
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
            "Кому выдать доступ?" if action == "/grant_access" else "У кого отозвать доступ?",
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
            owner,
            "Выдать доступ?" if user["action"] == "/grant_access" else "Отозвать доступ?",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[confirm]]),
        )
    elif action == f"access:{user['request']}" and user["target"]:
        target = user["target"]
        if user["action"] == "/revoke_access":
            if target in settings.admins:
                await bot.send_message(owner, "Администраторы заданы в настройках.")
                return
            await revoke(c, target)
            text = "Доступ отозван"
        else:
            await run(
                c,
                """INSERT INTO users(id,valid_after) VALUES (:id,:now)
                ON CONFLICT (id) DO UPDATE SET active=true,valid_after=:now WHERE NOT users.active""",
                id=target,
                now=int(time()),
            )
            text = "Доступ выдан"
        await run(c, "UPDATE users SET action=NULL,request=NULL,target=NULL WHERE id=:id", id=owner)
        await bot.send_message(owner, text)


async def revoke(c, owner):
    await run(
        c, "UPDATE users SET active=false,action=NULL,request=NULL,target=NULL WHERE id=:o", o=owner
    )
    await run(
        c,
        """UPDATE dialogs SET waiting=NULL,preview=NULL,chosen=NULL,channel_request=NULL,
        return_version=NULL WHERE owner=:o""",
        o=owner,
    )
    await run(
        c,
        """UPDATE jobs SET state='cancelled' WHERE dialog IN (SELECT id FROM dialogs WHERE owner=:o)
        AND state IN ('queued','working','paid')""",
        o=owner,
    )
    await run(
        c,
        """UPDATE releases SET state='cancelled' WHERE dialog IN (SELECT id FROM dialogs WHERE owner=:o)
        AND state='pending'""",
        o=owner,
    )
    await run(
        c,
        """UPDATE imports SET state='cancelled',payload=NULL,error='Загрузка отменена'
        WHERE owner=:o AND state IN ('queued','working','paid')""",
        o=owner,
    )


async def summary(c, bot, owner):
    data = await rows(
        c,
        """SELECT u.id,u.active,coalesce(sum(e.cost),0) spent,
        count(e.id) FILTER (WHERE e.cost IS NULL) missing
        FROM users u LEFT JOIN expenses e ON e.owner=u.id GROUP BY u.id ORDER BY u.id""",
    )
    total = await one(c, "SELECT coalesce(sum(cost),0) spent FROM expenses WHERE owner IS NULL")
    lines = [f"Без связи с автором: {total['spent']} USD"]
    for row in data:
        status = "есть доступ" if row["active"] else "нет доступа"
        note = " (неполные данные)" if row["missing"] else ""
        lines.append(f"{row['id']} · {status} · {row['spent']} USD{note}")
    await bot.send_message(owner, "\n".join(lines))
