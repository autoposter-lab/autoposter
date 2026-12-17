import logging
import re
from contextlib import suppress
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated
from uuid import uuid4
from zoneinfo import ZoneInfo

from aiogram import Bot, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, StateFilter
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, MessageOriginChannel
from pydantic import BeforeValidator, Field, PlainSerializer

from src.application.publication import PublicationService, parse_local_time
from src.application.publication_models import (
    ChannelDestination,
    DeliveryReceipt,
    ReleaseCard,
    ReleaseChange,
    ReleaseStatus,
    ReviewStatus,
)

from .common import ACTIVE_FORM, TEMPORARY_ERROR, send_chunks, shorten
from .grounding import format_report


logger = logging.getLogger(__name__)

MISSING_RELEASE = "Черновик не найден. Открой список готовых черновиков командой /release."
STALE_RELEASE = "Карточка устарела. Выбери действие в актуальной карточке."
STALE_DESTINATION = "Канал изменился. Открой актуальную карточку командой /release."
TIME_PROMPT = (
    "Укажи дату, время и часовой пояс. Пример: 2026-11-23 18:30 Europe/Moscow. "
    "Для неоднозначного времени добавь смещение, например +03:00."
)
RELEASE_STATUS = {
    ReleaseStatus.SCHEDULED: "Запланирован",
    ReleaseStatus.SENDING: "Отправляется",
    ReleaseStatus.PUBLISHED: "Опубликован",
    ReleaseStatus.CANCELLED: "Отменён",
    ReleaseStatus.FAILED: "Ошибка",
    ReleaseStatus.UNKNOWN: "Результат неизвестен",
}
REVIEW_STATUS = {
    ReviewStatus.PENDING: "Ожидает проверки",
    ReviewStatus.CHECKING: "Идёт проверка",
    ReviewStatus.PASSED: "Готова к выпуску",
    ReviewStatus.FAILED: "Проверка не пройдена",
}


class ReleaseForm(StatesGroup):
    edit = State()
    time = State()
    confirmation = State()
    reconcile = State()


class ReleaseOperation(StrEnum):
    OPEN = "o"
    EDIT = "e"
    SCHEDULE = "s"
    CANCEL = "c"
    RETRY = "t"
    RECONCILE = "r"


def _encode_base36(number: int) -> str:
    alphabet = "0123456789abcdefghijklmnopqrstuvwxyz"
    remaining = abs(number)
    digits = []
    while remaining:
        remaining, digit = divmod(remaining, 36)
        digits.append(alphabet[digit])
    encoded = "".join(reversed(digits)) or "0"
    return f"-{encoded}" if number < 0 else encoded


def _decode_base36(value: int | str) -> int:
    return int(value, 36) if isinstance(value, str) else value


# Четыре числа из PostgreSQL помещаются в лимит Telegram в 64 байта в системе счисления с основанием 36.
CallbackNumber = Annotated[
    int, Field(ge=-(2**63), le=2**63 - 1), BeforeValidator(_decode_base36), PlainSerializer(_encode_base36),
]


class ReleaseAction(CallbackData, prefix="p"):
    operation: ReleaseOperation
    number: CallbackNumber
    version: CallbackNumber
    revision: CallbackNumber
    channel_id: CallbackNumber = 0


class ConfirmReleaseTime(CallbackData, prefix="pt"):
    form: str
    channel_id: CallbackNumber


def _revision(card: ReleaseCard) -> int:
    return card.release.revision if card.release is not None else 0


def _button(text: str, operation: ReleaseOperation, card: ReleaseCard, *, channel_id: int = 0) -> InlineKeyboardButton:
    action = ReleaseAction(
        operation=operation, number=card.draft_number, version=card.version.id, revision=_revision(card),
        channel_id=channel_id,
    )
    return InlineKeyboardButton(text=text, callback_data=action.pack())


def open_release_button(draft_number: int) -> InlineKeyboardButton:
    action = ReleaseAction(operation=ReleaseOperation.OPEN, number=draft_number, version=0, revision=0)
    return InlineKeyboardButton(text="Открыть выпуск", callback_data=action.pack())


def _actions(card: ReleaseCard) -> dict[ReleaseOperation, str]:
    actions = {ReleaseOperation.EDIT: "Редактировать текст"}
    status = card.release.status if card.release is not None else None
    if status in {None, ReleaseStatus.CANCELLED, ReleaseStatus.FAILED}:
        actions[ReleaseOperation.SCHEDULE] = "Запланировать"
    if status == ReleaseStatus.SCHEDULED:
        actions[ReleaseOperation.SCHEDULE] = "Перенести"
        actions[ReleaseOperation.CANCEL] = "Отменить публикацию"
    if status == ReleaseStatus.FAILED and card.version.review == ReviewStatus.PASSED:
        actions[ReleaseOperation.RETRY] = "Повторить отправку"
    if status == ReleaseStatus.UNKNOWN:
        actions[ReleaseOperation.RECONCILE] = "Подтвердить опубликованное сообщение"
    actions[ReleaseOperation.OPEN] = "Обновить статус"
    return actions


def _available_actions(
    card: ReleaseCard, destination: ChannelDestination | None, *, dynamic: bool,
) -> dict[ReleaseOperation, str]:
    actions = _actions(card)
    if dynamic and (destination is None or card.release is not None and card.release.channel_id != destination.id):
        actions.pop(ReleaseOperation.SCHEDULE, None)
        actions.pop(ReleaseOperation.RETRY, None)
    return actions


def _target_channel(card: ReleaseCard, destination: ChannelDestination | None, *, dynamic: bool) -> int:
    if dynamic and card.release is not None:
        return card.release.channel_id
    return destination.id if destination is not None else 0


def _channel_label(destination: ChannelDestination | None, channel_id: int) -> str:
    if destination is not None and destination.id == channel_id:
        return f"«{destination.title}» ({channel_id})"
    return f"({channel_id})"


def _local_time(moment: datetime, zone: str, *, seconds: bool = False) -> str:
    precision = "seconds" if seconds else "minutes"
    return f"{moment.astimezone(ZoneInfo(zone)).isoformat(sep=' ', timespec=precision)} ({zone})"


def _release_summary(card: ReleaseCard) -> str:
    release = card.release
    if release is None:
        return "Выпуск без расписания."

    lines = [
        f"Выпуск. {RELEASE_STATUS[release.status]}.",
        f"Канал {release.channel_id}.",
        f"Срок {_local_time(release.scheduled_at, release.zone)}.",
    ]
    if release.retry_at is not None:
        lines.append(f"Повтор не раньше {_local_time(release.retry_at, release.zone, seconds=True)}.")
    if release.error:
        lines.append(release.error)
    if release.sent_at is not None:
        lines.append(f"Опубликован {_local_time(release.sent_at, release.zone, seconds=True)}.")
        delay = release.sent_at - release.scheduled_at
        if delay.total_seconds() > 0:
            lines.append(f"Опоздание {int(delay.total_seconds())} с.")
    if release.message_id is not None:
        lines.append(f"Канал {release.channel_id}, сообщение №{release.message_id}.")
    if release.sent_version_id is not None and release.sent_version_id != card.version.id:
        lines.append(f"Идентификатор опубликованной версии {release.sent_version_id}.")
    return "\n".join(lines)


async def _show_card(
    bot: Bot, editor_id: int, card: ReleaseCard | None, destination: ChannelDestination | None,
    *, dynamic: bool = False,
) -> None:
    if card is None:
        await send_chunks(bot, editor_id, MISSING_RELEASE)
        return

    target = _target_channel(card, destination, dynamic=dynamic)
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [_button(label, action, card, channel_id=target)]
        for action, label in _available_actions(card, destination, dynamic=dynamic).items()
    ])
    version = card.version
    topic = shorten(" ".join(card.topic.split()), 180)
    lines = [
        f"Черновик №{card.draft_number}. {topic}",
        f"Версия №{version.number}. {REVIEW_STATUS[version.review]}.",
        f"Канал {_channel_label(destination, target)}." if target else "Канал пока не подключён. Открой /channels.",
        _release_summary(card),
    ]
    if dynamic and target and (destination is None or destination.id != target):
        lines.append("Для этого выпуска канал отключён или изменился. Для нового канала создай новый черновик.")
    if version.review_error:
        lines.append(version.review_error)
    await send_chunks(bot, editor_id, "\n".join(lines), keyboard)
    await send_chunks(bot, editor_id, version.text)
    if version.report is not None and version.materials is not None:
        await send_chunks(bot, editor_id, format_report(version.report, version.materials))


async def _show_list(bot: Bot, editor_id: int, cards: list[ReleaseCard]) -> None:
    if not cards:
        await send_chunks(bot, editor_id, "Готовых черновиков пока нет. Открой задания командой /drafts.")
        return

    for start in range(0, len(cards), 10):
        lines = ["Готовые черновики"]
        rows = []
        for card in cards[start:start + 10]:
            topic = shorten(" ".join(card.topic.split()), 80)
            lines.append(f"№{card.draft_number}. {topic}\n{_release_summary(card)}")
            rows.append([_button(f"Открыть №{card.draft_number}", ReleaseOperation.OPEN, card)])
        await send_chunks(bot, editor_id, "\n\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows))


async def notify_release(bot: Bot, card: ReleaseCard) -> None:
    await send_chunks(
        bot, card.editor_id,
        f"Черновик №{card.draft_number}.\n{_release_summary(card)}\n\nКарточка /release {card.draft_number}",
        InlineKeyboardMarkup(inline_keyboard=[[_button("Открыть карточку", ReleaseOperation.OPEN, card)]]),
    )


def register_release_handlers(router: Router, service: PublicationService, destination: ChannelDestination | None) -> None:
    dynamic = destination is None

    async def current_destination(editor_id: int) -> ChannelDestination | None:
        return await service.get_destination(editor_id) if dynamic else destination

    async def show_card(bot: Bot, editor_id: int, card: ReleaseCard | None) -> None:
        await _show_card(bot, editor_id, card, await current_destination(editor_id), dynamic=dynamic)

    async def current_form(message: Message, state: FSMContext) -> dict | None:
        data = await state.get_data()
        form = await state.get_state()
        if dynamic and form in {ReleaseForm.edit.state, ReleaseForm.reconcile.state}:
            return data
        try:
            active = await current_destination(message.chat.id)
        except Exception as error:
            logger.warning("publication_destination_failed error=%s", type(error).__name__)
            await message.answer(TEMPORARY_ERROR, parse_mode=None)
            return None
        if active is None or data.get("publication_channel") != active.id:
            await message.answer(
                "Канал изменился. Закрой форму командой /cancel и открой карточку через /release.", parse_mode=None,
            )
            return None
        return {**data, "channel_title": active.title}

    async def show_change(bot: Bot, editor_id: int, change: ReleaseChange) -> None:
        if change.reason:
            await send_chunks(bot, editor_id, change.reason)
        if change.card is not None or not change.reason:
            await show_card(bot, editor_id, change.card)

    @router.message(Command("release"))
    async def open_release(message: Message, command: CommandObject) -> None:
        editor_id = message.chat.id
        argument = (command.args or "").strip()
        if argument and not re.fullmatch(r"[1-9][0-9]{0,18}", argument):
            await message.answer("Укажи номер черновика. Например, /release 27.", parse_mode=None)
            return
        try:
            if argument:
                await show_card(message.bot, editor_id, await service.get_card(editor_id, int(argument)))
            else:
                await _show_list(message.bot, editor_id, await service.list_cards(editor_id))
        except Exception as error:
            logger.warning("release_open_failed error=%s", type(error).__name__)
            await message.answer(TEMPORARY_ERROR, parse_mode=None)
            return

    @router.callback_query(ReleaseAction.filter())
    async def release_action(callback: CallbackQuery, callback_data: ReleaseAction, state: FSMContext) -> None:
        with suppress(TelegramAPIError):
            await callback.answer()
        bot, editor_id = callback.bot, callback.from_user.id
        operation = callback_data.operation
        if not dynamic and operation != ReleaseOperation.OPEN and callback_data.channel_id != destination.id:
            await send_chunks(bot, editor_id, STALE_DESTINATION)
            return
        number, version, revision = callback_data.number, callback_data.version, callback_data.revision
        try:
            active = await current_destination(editor_id)
            card = await service.get_card(editor_id, number)
            if card is None or operation == ReleaseOperation.OPEN:
                await _show_card(bot, editor_id, card, active, dynamic=dynamic)
                return
            target = _target_channel(card, active, dynamic=dynamic)
            if callback_data.channel_id != target:
                await send_chunks(bot, editor_id, STALE_DESTINATION)
                return
            if (
                version != card.version.id or revision != _revision(card)
                or operation not in _available_actions(card, active, dynamic=dynamic)
            ):
                await send_chunks(bot, editor_id, STALE_RELEASE)
                await _show_card(bot, editor_id, card, active, dynamic=dynamic)
                return
            if operation == ReleaseOperation.CANCEL:
                await show_change(bot, editor_id, await service.cancel(editor_id, number, version, revision))
                return
            if operation == ReleaseOperation.RETRY:
                kwargs = {"channel_id": target} if dynamic else {}
                change = await service.retry(editor_id, number, version, revision, datetime.now(UTC), **kwargs)
                await show_change(bot, editor_id, change)
                return
        except Exception as error:
            logger.warning("release_action_failed error=%s", type(error).__name__)
            await send_chunks(bot, editor_id, TEMPORARY_ERROR)
            return

        if await state.get_state() is not None:
            await send_chunks(bot, editor_id, ACTIVE_FORM)
            return
        data = {
            "publication_draft": number, "publication_channel": target,
            "publication_channel_label": _channel_label(active, target),
            "version": version, "revision": revision, "form": uuid4().hex,
        }
        await state.set_data(data)
        if operation == ReleaseOperation.EDIT:
            await state.set_state(ReleaseForm.edit)
            await send_chunks(bot, editor_id, f"Пришли полный текст новой версии черновика №{number}.")
        elif operation == ReleaseOperation.SCHEDULE:
            await state.set_state(ReleaseForm.time)
            await send_chunks(bot, editor_id, TIME_PROMPT)
        elif operation == ReleaseOperation.RECONCILE:
            await state.set_state(ReleaseForm.reconcile)
            await send_chunks(
                bot, editor_id,
                f"Открой канал {data['publication_channel_label']} и найди выпущенный пост. "
                "Перешли сюда оригинальное текстовое сообщение с указанием канала. "
                "Если поиск не дал результата, закрой форму через /cancel.",
            )

    @router.message(StateFilter(ReleaseForm.edit))
    async def enter_edit(message: Message, state: FSMContext) -> None:
        data = await current_form(message, state)
        if data is None:
            return
        if not message.text or not message.text.strip():
            await message.answer("Пришли полный текст новой версии.", parse_mode=None)
            return
        editor_id = message.chat.id
        try:
            change = await service.edit(editor_id, data["publication_draft"], data["version"], message.text)
        except Exception as error:
            logger.warning("release_edit_failed error=%s", type(error).__name__)
            await message.answer(TEMPORARY_ERROR, parse_mode=None)
            return
        if change.applied:
            await state.clear()
        await show_change(message.bot, editor_id, change)

    @router.message(StateFilter(ReleaseForm.time))
    async def enter_time(message: Message, state: FSMContext) -> None:
        data = await current_form(message, state)
        if data is None:
            return
        try:
            when, zone = parse_local_time(message.text or "")
        except ValueError as error:
            await message.answer(f"{error}\n\n{TIME_PROMPT}", parse_mode=None)
            return
        if when <= datetime.now(UTC):
            await message.answer("Укажи время в будущем.", parse_mode=None)
            return

        await state.update_data(when=when.isoformat(), zone=zone)
        channel_id = data["publication_channel"]
        await state.set_state(ReleaseForm.confirmation)
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="Подтвердить время",
            callback_data=ConfirmReleaseTime(form=data["form"], channel_id=channel_id).pack(),
        )]])
        await send_chunks(
            message.bot, message.chat.id,
            f"Выпуск черновика №{data['publication_draft']}.\nКанал «{data['channel_title']}» ({channel_id})."
            f"\nСрок {_local_time(when, zone)}.\nПодтверди время или отправь /cancel.",
            keyboard,
        )

    @router.message(StateFilter(ReleaseForm.confirmation))
    async def await_confirmation(message: Message, state: FSMContext) -> None:
        if await current_form(message, state) is not None:
            await message.answer("Нажми «Подтвердить время» или отправь /cancel.", parse_mode=None)

    @router.callback_query(ConfirmReleaseTime.filter())
    async def confirm_time(callback: CallbackQuery, callback_data: ConfirmReleaseTime, state: FSMContext) -> None:
        with suppress(TelegramAPIError):
            await callback.answer()
        bot, editor_id = callback.bot, callback.from_user.id
        data = await state.get_data()
        try:
            active = await current_destination(editor_id)
        except Exception as error:
            logger.warning("publication_destination_failed error=%s", type(error).__name__)
            await send_chunks(bot, editor_id, TEMPORARY_ERROR)
            return
        if (
            active is None
            or callback_data.channel_id != active.id
            or data.get("publication_channel") != active.id
            or data.get("form") != callback_data.form
            or await state.get_state() != ReleaseForm.confirmation.state
        ):
            await send_chunks(bot, editor_id, "Это подтверждение устарело. Открой карточку через /release.")
            return
        try:
            kwargs = {"channel_id": callback_data.channel_id} if dynamic else {}
            change = await service.schedule(
                editor_id, data["publication_draft"], data["version"], data["revision"],
                datetime.fromisoformat(data["when"]), data["zone"], datetime.now(UTC), **kwargs,
            )
        except Exception as error:
            logger.warning("release_schedule_failed error=%s", type(error).__name__)
            await send_chunks(bot, editor_id, TEMPORARY_ERROR)
            return
        await state.clear()
        await show_change(bot, editor_id, change)

    @router.message(StateFilter(ReleaseForm.reconcile))
    async def reconcile(message: Message, state: FSMContext) -> None:
        data = await current_form(message, state)
        if data is None:
            return
        origin = message.forward_origin
        if not isinstance(origin, MessageOriginChannel) or not message.text:
            await message.answer(
                "Перешли оригинальный текстовый пост из канала с указанием источника.", parse_mode=None,
            )
            return
        if origin.chat.id != data["publication_channel"]:
            await message.answer(f"Перешли пост из канала {data['publication_channel_label']}.", parse_mode=None)
            return
        editor_id = message.chat.id
        receipt = DeliveryReceipt(origin.chat.id, origin.message_id, origin.date)
        try:
            change = await service.reconcile(
                editor_id, data["publication_draft"], data["revision"], receipt, message.text,
            )
        except Exception as error:
            logger.warning("release_reconcile_failed error=%s", type(error).__name__)
            await message.answer(TEMPORARY_ERROR, parse_mode=None)
            return
        if change.applied:
            await state.clear()
        await show_change(message.bot, editor_id, change)
