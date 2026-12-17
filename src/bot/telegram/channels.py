import logging
import secrets
from contextlib import suppress
from enum import StrEnum
from uuid import uuid4

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    ChatAdministratorRights,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    KeyboardButtonRequestChat,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

from src.application.publication import DestinationVerifier, PublicationService
from src.application.publication_models import DestinationError

from .common import ACTIVE_FORM, TEMPORARY_ERROR


logger = logging.getLogger(__name__)


class ChannelForm(StatesGroup):
    select = State()
    confirm_connect = State()
    confirm_disconnect = State()


class ChannelOperation(StrEnum):
    OPEN = "o"
    CONNECT = "c"
    DISCONNECT = "d"


class ChannelAction(CallbackData, prefix="ch"):
    operation: ChannelOperation


class ConfirmChannel(CallbackData, prefix="chc"):
    nonce: str


def channels_button() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="Мои каналы", callback_data=ChannelAction(operation=ChannelOperation.OPEN).pack(),
        )
    ]])


def _action_button(text: str, operation: ChannelOperation) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=ChannelAction(operation=operation).pack())


def _confirm_button(nonce: str, text: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=text, callback_data=ConfirmChannel(nonce=nonce).pack())
    ]])


def _selector(request_id: int) -> ReplyKeyboardMarkup:
    bot_rights = ChatAdministratorRights(
        is_anonymous=False,
        can_manage_chat=True,
        can_delete_messages=False,
        can_manage_video_chats=False,
        can_restrict_members=False,
        can_promote_members=False,
        can_change_info=False,
        can_invite_users=False,
        can_post_stories=False,
        can_edit_stories=False,
        can_delete_stories=False,
        can_send_welcome_messages=False,
        can_post_messages=True,
        can_edit_messages=False,
    )
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(
            text="Выбрать канал",
            request_chat=KeyboardButtonRequestChat(
                request_id=request_id,
                chat_is_channel=True,
                chat_is_created=True,
                user_administrator_rights=bot_rights.model_copy(update={"can_promote_members": True}),
                bot_administrator_rights=bot_rights,
                request_title=True,
            ),
        )]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


def register_channel_handlers(
    router: Router, service: PublicationService, verifier: DestinationVerifier,
) -> None:
    async def show_channels(bot: Bot, editor_id: int) -> None:
        destination = await service.get_destination(editor_id)
        if destination is None:
            text = "Канал пока не подключён. Выбери свой Telegram-канал для согласованных публикаций."
            rows = [[_action_button("Подключить канал", ChannelOperation.CONNECT)]]
        else:
            text = f"Подключён канал «{destination.title}» ({destination.id})."
            rows = [
                [_action_button("Сменить канал", ChannelOperation.CONNECT)],
                [_action_button("Отключить канал", ChannelOperation.DISCONNECT)],
            ]
        await bot.send_message(
            editor_id, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows), parse_mode=None,
        )

    async def begin_selection(bot: Bot, editor_id: int, state: FSMContext) -> None:
        if await state.get_state() is not None:
            await bot.send_message(editor_id, ACTIVE_FORM, parse_mode=None)
            return
        request_id = secrets.randbelow(2**31 - 1) + 1
        await state.set_data({"channel_request_id": request_id})
        await state.set_state(ChannelForm.select)
        await bot.send_message(
            editor_id,
            "Выбери свой канал. Telegram предложит дать боту право публиковать сообщения. "
            "После выдачи прав и проверки подтверди подключение здесь. Для отмены отправь /cancel.",
            reply_markup=_selector(request_id),
            parse_mode=None,
        )

    @router.message(Command("channels"))
    async def list_channels(message: Message) -> None:
        try:
            await show_channels(message.bot, message.chat.id)
        except Exception as error:
            logger.warning("channel_list_failed error=%s", type(error).__name__)
            await message.answer(TEMPORARY_ERROR, parse_mode=None)

    @router.message(Command("connectchannel"))
    async def connect_channel(message: Message, state: FSMContext) -> None:
        try:
            await begin_selection(message.bot, message.chat.id, state)
        except Exception as error:
            logger.warning("channel_selection_start_failed error=%s", type(error).__name__)
            await message.answer(TEMPORARY_ERROR, parse_mode=None)

    @router.callback_query(ChannelAction.filter())
    async def channel_action(callback: CallbackQuery, callback_data: ChannelAction, state: FSMContext) -> None:
        with suppress(TelegramAPIError):
            await callback.answer()
        bot, editor_id = callback.bot, callback.from_user.id
        try:
            if callback_data.operation == ChannelOperation.OPEN:
                await show_channels(bot, editor_id)
            elif callback_data.operation == ChannelOperation.CONNECT:
                await begin_selection(bot, editor_id, state)
            elif await state.get_state() is not None:
                await bot.send_message(editor_id, ACTIVE_FORM, parse_mode=None)
            else:
                destination = await service.get_destination(editor_id)
                if destination is None:
                    await show_channels(bot, editor_id)
                    return
                nonce = uuid4().hex
                await state.set_data({"channel_id": destination.id, "channel_nonce": nonce})
                await state.set_state(ChannelForm.confirm_disconnect)
                await bot.send_message(
                    editor_id,
                    f"Отключить «{destination.title}» ({destination.id})? "
                    "Запланированные выпуски в этот канал будут остановлены.",
                    reply_markup=_confirm_button(nonce, "Подтвердить отключение"),
                    parse_mode=None,
                )
        except Exception as error:
            logger.warning("channel_action_failed error=%s", type(error).__name__)
            await bot.send_message(editor_id, TEMPORARY_ERROR, parse_mode=None)

    @router.message(F.chat_shared)
    async def selected_channel(message: Message, state: FSMContext) -> None:
        shared = message.chat_shared
        data = await state.get_data()
        if (
            shared is None
            or await state.get_state() != ChannelForm.select.state
            or data.get("channel_request_id") != shared.request_id
        ):
            await message.answer("Выбор устарел. Открой /channels.", parse_mode=None)
            return

        # Один запрос выбора используется только один раз.
        await state.clear()
        editor_id = message.chat.id
        try:
            destination = await verifier.verify_destination(shared.chat_id, editor_id=editor_id)
            current = await service.get_destination(editor_id)
        except DestinationError as error:
            await message.answer(str(error), reply_markup=ReplyKeyboardRemove(), parse_mode=None)
            return
        except Exception as error:
            logger.warning("channel_selection_failed error=%s", type(error).__name__)
            await message.answer(TEMPORARY_ERROR, reply_markup=ReplyKeyboardRemove(), parse_mode=None)
            return

        nonce = uuid4().hex
        await state.set_data({
            "channel_id": destination.id,
            "channel_nonce": nonce,
            "channel_previous_id": current.id if current is not None else None,
        })
        await state.set_state(ChannelForm.confirm_connect)
        await message.answer("Канал и права проверены.", reply_markup=ReplyKeyboardRemove(), parse_mode=None)
        notice = (
            f"\nКанал «{current.title}» будет отключён. Его запланированные выпуски будут остановлены."
            if current is not None and current.id != destination.id else ""
        )
        await message.answer(
            f"Подключить «{destination.title}» ({destination.id})?{notice}",
            reply_markup=_confirm_button(nonce, "Подтвердить подключение"),
            parse_mode=None,
        )

    @router.callback_query(ConfirmChannel.filter())
    async def confirm_channel(callback: CallbackQuery, callback_data: ConfirmChannel, state: FSMContext) -> None:
        with suppress(TelegramAPIError):
            await callback.answer()
        bot, editor_id = callback.bot, callback.from_user.id
        data = await state.get_data()
        form = await state.get_state()
        if (
            form not in {ChannelForm.confirm_connect.state, ChannelForm.confirm_disconnect.state}
            or data.get("channel_nonce") != callback_data.nonce
        ):
            await bot.send_message(editor_id, "Подтверждение устарело. Открой /channels.", parse_mode=None)
            return

        # Не допускаем повтора подтверждения после успешной записи.
        await state.clear()
        try:
            if form == ChannelForm.confirm_connect.state:
                current = await service.get_destination(editor_id)
                if (current.id if current else None) != data["channel_previous_id"]:
                    await bot.send_message(editor_id, "Подключение изменилось. Открой /channels.", parse_mode=None)
                    return
                destination = await verifier.verify_destination(data["channel_id"], editor_id=editor_id)
                if not await service.connect_destination(editor_id, destination):
                    await bot.send_message(
                        editor_id, "Канал уже подключён другим редактором или сейчас идёт отправка поста. "
                        "Проверь /channels и попробуй ещё раз.",
                        parse_mode=None,
                    )
                    return
                await bot.send_message(editor_id, f"Канал «{destination.title}» подключён.", parse_mode=None)
            elif await service.disconnect_destination(editor_id, data["channel_id"]):
                await bot.send_message(
                    editor_id,
                    "Канал отключён. Права бота можно отозвать в настройках администраторов канала.",
                    parse_mode=None,
                )
            else:
                await bot.send_message(
                    editor_id, "Подключение изменилось или сейчас идёт отправка поста. Открой /channels.",
                    parse_mode=None,
                )
                return
            await show_channels(bot, editor_id)
        except DestinationError as error:
            await bot.send_message(editor_id, str(error), parse_mode=None)
        except Exception as error:
            logger.warning("channel_confirmation_failed error=%s", type(error).__name__)
            await bot.send_message(editor_id, TEMPORARY_ERROR, parse_mode=None)
