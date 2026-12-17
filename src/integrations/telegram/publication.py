import json
from datetime import UTC, datetime
from http import HTTPStatus
from typing import cast

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.session.base import Response
from aiogram.enums import ChatType
from aiogram.exceptions import (
    AiogramError,
    TelegramAPIError,
    TelegramBadRequest,
    TelegramEntityTooLarge,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramServerError,
    TelegramUnauthorizedError,
)
from aiogram.methods import SendMessage
from aiogram.methods.base import TelegramMethod, TelegramType
from aiogram.types import ChatFullInfo, ChatMemberAdministrator, ChatMemberOwner, LinkPreviewOptions, Message
from aiohttp import ClientError, ClientTimeout

from src.application.publication_models import (
    ChannelDestination,
    DeliveryAttempt,
    DeliveryKind,
    DeliveryOutcome,
    DeliveryReceipt,
    DestinationError,
)

_TELEGRAM_ERRORS = (AiogramError, ClientError, OSError, UnicodeError)
_UNKNOWN_DELIVERY = 'Telegram не подтвердил результат отправки. Проверьте канал.'
_UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class PublicationSession(AiohttpSession):
    def __init__(self, *, channel_id: int | None, proxy: str | None = None) -> None:
        super().__init__(proxy=proxy)
        self._channel_id = channel_id

    def _is_publication(self, method: TelegramMethod[TelegramType]) -> bool:
        if not isinstance(method, SendMessage):
            return False
        if self._channel_id is None:
            return type(method.chat_id) is int and method.chat_id < 0
        return method.chat_id == self._channel_id

    async def make_request(
        self,
        bot: Bot,
        method: TelegramMethod[TelegramType],
        timeout: int | None = None,
    ) -> TelegramType:
        if not self._is_publication(method):
            return await super().make_request(bot, method, timeout)

        url = self.api.api_url(token=bot.token, method=method.__api_method__)
        form = self.build_form_data(bot=bot, method=method)
        try:
            session = await self.create_session()
            # HTTP 307 и 308 могут повторить POST с тем же текстом по другому адресу.
            async with session.post(
                url,
                data=form,
                timeout=ClientTimeout(total=self.timeout if timeout is None else timeout),
                allow_redirects=False,
            ) as response:
                status_code = response.status
                content = await response.text()
        except (TimeoutError, ClientError):
            raise TelegramNetworkError(method, 'Telegram request failed') from None

        return cast(TelegramType, self.check_response(bot, method, status_code, content).result)

    def check_response(
        self,
        bot: Bot,
        method: TelegramMethod[TelegramType],
        status_code: int,
        content: str,
    ) -> Response[TelegramType]:
        if not self._is_publication(method):
            return super().check_response(bot, method, status_code, content)

        if HTTPStatus.MULTIPLE_CHOICES <= status_code < HTTPStatus.BAD_REQUEST:
            raise TelegramAPIError(method, 'Unexpected Telegram redirect')
        if status_code >= HTTPStatus.INTERNAL_SERVER_ERROR:
            raise TelegramServerError(method, 'Telegram server error')

        if status_code >= HTTPStatus.BAD_REQUEST:
            # Подтверждённый отказ требует согласия HTTP-статуса и тела ответа Telegram.
            try:
                body = json.loads(content)
            except (ValueError, RecursionError):
                raise TelegramAPIError(method, 'Invalid Telegram error response') from None
            if not isinstance(body, dict) or body.get('ok') is not False or body.get('error_code') != status_code:
                raise TelegramAPIError(method, 'Invalid Telegram error response')

        # aiogram проверяет retry_after в теле ответа до проверки HTTP-статуса.
        # Повтор допустим только после подтверждённого HTTP 429.
        try:
            return super().check_response(bot, method, status_code, content)
        except TelegramRetryAfter:
            if status_code == HTTPStatus.TOO_MANY_REQUESTS:
                raise
            raise TelegramAPIError(method, 'Unexpected Telegram response') from None


class TelegramPublisher:
    """Использует PublicationSession для проверки HTTP-статуса перед разрешением повтора."""

    def __init__(self, bot: Bot, channel_id: int | None, *, timeout: float = 15) -> None:
        self._bot = bot
        self._dynamic = channel_id is None
        self._channel_id = channel_id if type(channel_id) is int and channel_id < 0 else None
        self._timeout = timeout

    async def verify_destination(
        self, channel_id: int | None = None, *, editor_id: int | None = None,
    ) -> ChannelDestination:
        if not self._dynamic:
            if channel_id is not None and channel_id != self._channel_id:
                raise DestinationError('Канал выпуска не совпадает с настроенным каналом.')
            channel_id = self._channel_id
        if type(channel_id) is not int or channel_id >= 0:
            raise DestinationError('Укажите числовой идентификатор канала Telegram.')
        if editor_id is not None and (type(editor_id) is not int or editor_id <= 0):
            raise DestinationError('Не удалось определить владельца канала.')

        try:
            chat = await self._bot.get_chat(channel_id, request_timeout=self._timeout)
            if (
                not isinstance(chat, ChatFullInfo)
                or chat.id != channel_id
                or chat.type != ChatType.CHANNEL
                or not chat.title
            ):
                raise DestinationError('Идентификатор публикации должен указывать на канал Telegram.')

            member = await self._bot.get_chat_member(
                channel_id, self._bot.id, request_timeout=self._timeout,
            )
        except _TELEGRAM_ERRORS:
            raise DestinationError(
                'Не удалось проверить канал публикации в Telegram. Проверьте доступ бота к каналу.'
            ) from None

        if (
            not isinstance(member, ChatMemberAdministrator)
            or member.user.id != self._bot.id
            or not member.user.is_bot
            or not member.can_post_messages
        ):
            raise DestinationError('Боту нужны права администратора на публикацию сообщений в канале.')

        if editor_id is not None:
            try:
                owner = await self._bot.get_chat_member(
                    channel_id, editor_id, request_timeout=self._timeout,
                )
            except _TELEGRAM_ERRORS:
                raise DestinationError('Не удалось проверить владельца канала в Telegram.') from None
            if (
                not isinstance(owner, ChatMemberOwner)
                or owner.user.id != editor_id
                or owner.user.is_bot
            ):
                raise DestinationError('Подключить канал и публиковать в нём может его владелец.')

        return ChannelDestination(channel_id, chat.title)

    async def deliver(self, attempt: DeliveryAttempt) -> DeliveryOutcome:
        channel_id = attempt.channel_id
        if self._dynamic:
            try:
                # Права могли измениться с момента подключения или назначения выпуска.
                await self.verify_destination(channel_id, editor_id=attempt.editor_id)
            except DestinationError as error:
                return DeliveryOutcome(DeliveryKind.REJECTED, reason=str(error))
        elif self._channel_id is None or channel_id != self._channel_id:
            return DeliveryOutcome(DeliveryKind.REJECTED, reason='Канал выпуска не совпадает с настроенным каналом.')

        try:
            message = await self._bot.send_message(
                chat_id=channel_id,
                text=attempt.text,
                parse_mode=None,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
                disable_web_page_preview=None,
                request_timeout=self._timeout,
            )
        except TelegramRetryAfter as error:
            if error.retry_after <= 0:
                return DeliveryOutcome(DeliveryKind.UNKNOWN, reason=_UNKNOWN_DELIVERY)
            return DeliveryOutcome(
                DeliveryKind.RATE_LIMITED,
                retry_after=error.retry_after,
                reason='Telegram временно ограничил частоту отправки.',
            )
        except TelegramBadRequest:
            return DeliveryOutcome(
                DeliveryKind.REJECTED, reason='Telegram отклонил параметры публикации. Проверьте текст и канал.',
            )
        except (TelegramForbiddenError, TelegramUnauthorizedError):
            return DeliveryOutcome(
                DeliveryKind.REJECTED, reason='Telegram отклонил запрос из-за доступа. Проверьте права бота и канал.',
            )
        except TelegramNotFound:
            return DeliveryOutcome(DeliveryKind.REJECTED, reason='Telegram не нашёл канал публикации.')
        except TelegramEntityTooLarge:
            return DeliveryOutcome(DeliveryKind.REJECTED, reason='Размер публикации превышает ограничение Telegram.')
        except _TELEGRAM_ERRORS:
            return DeliveryOutcome(DeliveryKind.UNKNOWN, reason=_UNKNOWN_DELIVERY)

        if (
            not isinstance(message, Message)
            or message.chat.id != channel_id
            or message.chat.type != ChatType.CHANNEL
            or message.message_id <= 0
            or message.text != attempt.text
            or message.date.utcoffset() is None
            or message.date <= _UNIX_EPOCH
        ):
            return DeliveryOutcome(DeliveryKind.UNKNOWN, reason=_UNKNOWN_DELIVERY)

        return DeliveryOutcome(
            DeliveryKind.SENT,
            receipt=DeliveryReceipt(channel_id, message.message_id, message.date.astimezone(UTC)),
        )
