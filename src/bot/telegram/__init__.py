import logging
import re
from contextlib import suppress
from uuid import UUID, uuid4

from aiogram import Bot, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, StateFilter
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from src.application.drafts import DraftService
from src.application.models import MAX_TELEGRAM_CHARS, DraftJob, DraftRequest, JobStatus, RequestConflict


logger = logging.getLogger(__name__)

STATUS_TEXT = {
    JobStatus.QUEUED: "В очереди на генерацию.",
    JobStatus.RUNNING: "Черновик готовится.",
    JobStatus.READY: "Готово.",
    JobStatus.FAILED: "Не удалось подготовить черновик.",
    JobStatus.INTERRUPTED: "Генерация прервалась. Её можно запустить снова.",
}
RETRYABLE_STATUSES = {JobStatus.FAILED, JobStatus.INTERRUPTED}
RANGE_PROMPT = (
    "Укажи минимальный и максимальный объём в символах с пробелами. Например, 100-200. "
    f"Допустимы значения от 1 до {MAX_TELEGRAM_CHARS} включительно."
)
TEMPORARY_ERROR = "Сейчас не удалось выполнить действие. Попробуй ещё раз."
MISSING_DRAFT = "Задание не найдено. Актуальный список можно открыть командой /drafts."


class DraftForm(StatesGroup):
    topic = State()
    audience = State()
    length = State()
    confirmation = State()


class ConfirmDraft(CallbackData, prefix="confirm"):
    request_id: UUID


class OpenDraft(CallbackData, prefix="open"):
    request_id: UUID


class RetryDraft(CallbackData, prefix="retry"):
    request_id: UUID
    attempt: int


def _shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _retry_button(job: DraftJob) -> InlineKeyboardButton:
    return InlineKeyboardButton(
        text="Повторить", callback_data=RetryDraft(request_id=job.id, attempt=job.attempt).pack()
    )


async def _show_job(bot: Bot, editor_id: int, job: DraftJob) -> None:
    if job.status == JobStatus.READY and job.text is not None:
        await bot.send_message(editor_id, f"Черновик №{job.draft_number} готов.", parse_mode=None)
        await bot.send_message(editor_id, job.text, parse_mode=None)
        return

    status = STATUS_TEXT[job.status]
    if job.error:
        status = f"{status}\n{job.error}"

    keyboard = None
    if job.status in RETRYABLE_STATUSES:
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[_retry_button(job)]])
    await bot.send_message(editor_id, status, reply_markup=keyboard, parse_mode=None)


async def notify_result(bot: Bot, job: DraftJob) -> None:
    await _show_job(bot, job.editor_id, job)


def build_router(service: DraftService, editor_ids: frozenset[int]) -> Router:
    router = Router(name="drafts")

    async def editor_message(message: Message) -> bool:
        return (
            message.chat.type == ChatType.PRIVATE
            and message.from_user is not None
            and message.from_user.id in editor_ids
        )

    async def editor_callback(callback: CallbackQuery) -> bool:
        return (
            callback.message is not None
            and callback.message.chat.type == ChatType.PRIVATE
            and callback.from_user.id in editor_ids
        )

    router.message.filter(editor_message)
    router.callback_query.filter(editor_callback)

    @router.message(Command("start", "help"))
    async def show_help(message: Message) -> None:
        await message.answer(
            "Чтобы подготовить черновик поста, отправь /newpost. "
            "Бот спросит тему, аудиторию и объём и покажет задание перед запуском.\n\n"
            "/drafts покажет сохранённые задания и черновики. /cancel отменит заполнение формы.",
            parse_mode=None,
        )

    @router.message(Command("newpost"))
    async def start_form(message: Message, state: FSMContext) -> None:
        await state.set_data({"request_id": str(uuid4())})
        await state.set_state(DraftForm.topic)
        await message.answer("Укажи тему поста.", parse_mode=None)

    @router.message(Command("cancel"))
    async def cancel_form(message: Message, state: FSMContext) -> None:
        if await state.get_state() is None:
            await message.answer("Сейчас нет формы для отмены.", parse_mode=None)
            return
        await state.clear()
        await message.answer("Заполнение отменено. Чтобы начать снова, отправь /newpost.", parse_mode=None)

    @router.message(Command("drafts"))
    async def list_drafts(message: Message) -> None:
        try:
            jobs = await service.list_recent(message.chat.id)
        except Exception as error:
            logger.warning("draft_list_failed error=%s", type(error).__name__)
            await message.answer(TEMPORARY_ERROR, parse_mode=None)
            return

        if not jobs:
            await message.answer(
                "Сохранённых заданий пока нет. Создай задание командой /newpost.", parse_mode=None
            )
            return

        lines = ["Последние задания"]
        rows = []
        for position, job in enumerate(jobs, start=1):
            topic = _shorten(" ".join(job.request.topic.split()), 60)
            number = f" №{job.draft_number}" if job.draft_number is not None else ""
            lines.append(f"{position}. {topic}{number}\n{STATUS_TEXT[job.status]}")
            row = [InlineKeyboardButton(
                text=f"Открыть {position}", callback_data=OpenDraft(request_id=job.id).pack()
            )]
            if job.status in RETRYABLE_STATUSES:
                row.append(_retry_button(job))
            rows.append(row)

        keyboard = InlineKeyboardMarkup(inline_keyboard=rows)
        await message.answer("\n\n".join(lines), reply_markup=keyboard, parse_mode=None)

    @router.message(StateFilter(DraftForm.topic))
    async def enter_topic(message: Message, state: FSMContext) -> None:
        topic = (message.text or "").strip()
        if "\x00" in topic:
            await message.answer("В теме есть недопустимый символ. Введи текст ещё раз.", parse_mode=None)
            return
        if not topic:
            await message.answer("Введи тему поста текстом.", parse_mode=None)
            return
        await state.update_data(topic=topic)
        await state.set_state(DraftForm.audience)
        await message.answer("Для кого этот пост? Опиши аудиторию.", parse_mode=None)

    @router.message(StateFilter(DraftForm.audience))
    async def enter_audience(message: Message, state: FSMContext) -> None:
        audience = (message.text or "").strip()
        if "\x00" in audience:
            await message.answer("В описании аудитории есть недопустимый символ. Введи текст ещё раз.", parse_mode=None)
            return
        if not audience:
            await message.answer("Опиши аудиторию текстом.", parse_mode=None)
            return
        await state.update_data(audience=audience)
        await state.set_state(DraftForm.length)
        await message.answer(RANGE_PROMPT, parse_mode=None)

    @router.message(StateFilter(DraftForm.length))
    async def enter_length(message: Message, state: FSMContext) -> None:
        length = re.fullmatch(r"\s*([0-9]{1,4})\s*[-–—]\s*([0-9]{1,4})\s*", message.text or "")
        if length is None:
            await message.answer(RANGE_PROMPT, parse_mode=None)
            return

        data = await state.get_data()
        try:
            request = DraftRequest(data["topic"], data["audience"], int(length[1]), int(length[2]))
        except ValueError:
            await message.answer(RANGE_PROMPT, parse_mode=None)
            return

        topic = _shorten(request.topic, 500)
        audience = _shorten(request.audience, 500)
        summary = (
            f"Проверь задание\n\nТема\n{topic}\n\nАудитория\n{audience}\n\n"
            f"Объём от {request.min_chars} до {request.max_chars} символов с пробелами. Язык русский."
        )
        if topic != request.topic or audience != request.audience:
            summary += "\n\nДлинные поля в предпросмотре сокращены. В задании сохранится полный текст."
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="Подтвердить", callback_data=ConfirmDraft(request_id=UUID(data["request_id"])).pack()
        )]])
        await state.update_data(min_chars=request.min_chars, max_chars=request.max_chars)
        await state.set_state(DraftForm.confirmation)
        await message.answer(summary, reply_markup=keyboard, parse_mode=None)

    @router.callback_query(ConfirmDraft.filter())
    async def confirm(
        callback: CallbackQuery, callback_data: ConfirmDraft, state: FSMContext, bot: Bot
    ) -> None:
        with suppress(TelegramAPIError):
            await callback.answer()
        editor_id = callback.from_user.id
        request_id = callback_data.request_id
        data = await state.get_data()
        is_pending = (
            await state.get_state() == DraftForm.confirmation.state
            and data.get("request_id") == str(request_id)
        )
        try:
            if is_pending:
                request = DraftRequest(data["topic"], data["audience"], data["min_chars"], data["max_chars"])
                job = await service.submit(request_id, editor_id, request)
            else:
                job = await service.get(editor_id, request_id)
        except RequestConflict:
            await bot.send_message(
                editor_id, "Не удалось подтвердить задание. Начни заново командой /newpost.", parse_mode=None
            )
            return
        except Exception as error:
            logger.warning("draft_confirm_failed id=%s error=%s", request_id, type(error).__name__)
            await bot.send_message(editor_id, TEMPORARY_ERROR, parse_mode=None)
            return

        if is_pending:
            await state.clear()
        if job is None:
            await bot.send_message(
                editor_id, "Эта форма уже закрыта. Новое задание можно создать командой /newpost.", parse_mode=None
            )
            return
        await _show_job(bot, editor_id, job)

    @router.callback_query(OpenDraft.filter())
    @router.callback_query(RetryDraft.filter())
    async def show_draft(callback: CallbackQuery, callback_data: OpenDraft | RetryDraft, bot: Bot) -> None:
        with suppress(TelegramAPIError):
            await callback.answer()
        editor_id = callback.from_user.id
        request_id = callback_data.request_id
        try:
            job = await service.get(editor_id, request_id)
            if (
                isinstance(callback_data, RetryDraft)
                and job is not None
                and job.status in RETRYABLE_STATUSES
                and callback_data.attempt == job.attempt
            ):
                job = await service.retry(editor_id, request_id)
        except Exception as error:
            logger.warning("draft_action_failed id=%s error=%s", request_id, type(error).__name__)
            await bot.send_message(editor_id, TEMPORARY_ERROR, parse_mode=None)
            return

        if job is None:
            await bot.send_message(editor_id, MISSING_DRAFT, parse_mode=None)
            return
        await _show_job(bot, editor_id, job)

    return router
