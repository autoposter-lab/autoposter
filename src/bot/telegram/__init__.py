import logging
from contextlib import suppress
from uuid import UUID, uuid4

from aiogram import Bot, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, StateFilter
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReplyKeyboardRemove,
)

from src.application.drafts import DraftService
from src.application.grounding_models import MaterialSet
from src.application.models import DraftJob, DraftRequest, JobStatus, RequestConflict
from src.application.publication import DestinationVerifier, PublicationService
from src.application.publication_models import ChannelDestination
from src.application.series import SeriesService

from .common import (
    ACTIVE_FORM,
    RANGE_PROMPT,
    RETRYABLE_STATUSES,
    STATUS_TEXT,
    TEMPORARY_ERROR,
    parse_length,
    send_chunks,
    shorten,
    show_grounding_report,
)

from .grounding import (
    FACTS_PROMPT,
    FRAGMENTS_PROMPT,
    format_materials,
    parse_fact,
    parse_fragment,
)
from .publication import open_release_button, register_release_handlers
from .channels import ChannelForm, channels_button, register_channel_handlers
from .series import notify_series_result, register_series_handlers


logger = logging.getLogger(__name__)

MISSING_DRAFT = "Задание не найдено. Актуальный список можно открыть командой /drafts."


class DraftForm(StatesGroup):
    topic = State()
    audience = State()
    length = State()
    fragments = State()
    facts = State()
    confirmation = State()


class ConfirmDraft(CallbackData, prefix="confirm"):
    request_id: UUID


class OpenDraft(CallbackData, prefix="open"):
    request_id: UUID


class RetryDraft(CallbackData, prefix="retry"):
    request_id: UUID
    attempt: int


class ViewMaterials(CallbackData, prefix="materials"):
    request_id: UUID


class ReviseMaterials(CallbackData, prefix="revise"):
    request_id: UUID


def _retry_button(job: DraftJob) -> InlineKeyboardButton:
    return InlineKeyboardButton(
        text="Повторить", callback_data=RetryDraft(request_id=job.id, attempt=job.attempt).pack()
    )


def _job_keyboard(job: DraftJob, *, publication_enabled: bool) -> InlineKeyboardMarkup | None:
    rows = []
    if job.status in RETRYABLE_STATUSES:
        rows.append([_retry_button(job)])
    if publication_enabled and job.status == JobStatus.READY and job.draft_number is not None:
        rows.append([open_release_button(job.draft_number)])
    if job.request.materials is not None:
        rows.append([InlineKeyboardButton(
            text="Исходные материалы", callback_data=ViewMaterials(request_id=job.id).pack()
        )])
        rows.append([InlineKeyboardButton(
            text="Уточнить материалы", callback_data=ReviseMaterials(request_id=job.id).pack()
        )])
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


async def _show_job(bot: Bot, editor_id: int, job: DraftJob, *, publication_enabled: bool = False) -> None:
    keyboard = _job_keyboard(job, publication_enabled=publication_enabled)
    if job.status == JobStatus.READY and job.text is not None:
        await bot.send_message(
            editor_id, f"Черновик №{job.draft_number} готов.", reply_markup=keyboard, parse_mode=None,
        )
        if job.request.materials is None:
            await bot.send_message(editor_id, job.text, parse_mode=None)
        else:
            await send_chunks(bot, editor_id, job.text)
    else:
        status = STATUS_TEXT[job.status]
        if job.error:
            status = f"{status}\n{job.error}"
        await send_chunks(bot, editor_id, status, keyboard)

    await show_grounding_report(bot, editor_id, job)


def _make_request(data: dict) -> DraftRequest:
    materials = None
    if data.get("grounded"):
        materials = MaterialSet.model_validate({"fragments": data["fragments"], "facts": data["facts"]})
    return DraftRequest(
        data["topic"], data["audience"], data["min_chars"], data["max_chars"],
        language=data.get("language", "ru"), materials=materials,
    )


async def _show_confirmation(message: Message, state: FSMContext, data: dict, request: DraftRequest) -> None:
    topic = shorten(request.topic, 500)
    audience = shorten(request.audience, 500)
    summary = (
        f"Проверь задание\n\nТема\n{topic}\n\nАудитория\n{audience}\n\n"
        f"Объём от {request.min_chars} до {request.max_chars} символов с пробелами. Язык русский."
    )
    if request.materials is not None:
        fragments_count = len(request.materials.fragments)
        facts_count = len(request.materials.facts)
        summary += f"\n\nРежим «По материалам»\nФрагментов {fragments_count}. Обязательных сведений {facts_count}."
    if topic != request.topic or audience != request.audience:
        summary += "\n\nДлинные поля в предпросмотре сокращены. В задании сохранится полный текст."
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="Подтвердить", callback_data=ConfirmDraft(request_id=UUID(data["request_id"])).pack()
    )]])
    await state.set_state(DraftForm.confirmation)
    await message.answer(summary, reply_markup=keyboard, parse_mode=None)


async def notify_result(bot: Bot, job: DraftJob, *, publication_enabled: bool = False) -> None:
    if job.series_id is not None and job.series_number is not None:
        await notify_series_result(
            bot, job, job.series_id, job.series_number, publication_enabled=publication_enabled,
        )
        return
    await _show_job(bot, job.editor_id, job, publication_enabled=publication_enabled)


def build_router(
    service: DraftService, editor_ids: frozenset[int], *, series_service: SeriesService | None = None,
    publication_service: PublicationService | None = None, destination: ChannelDestination | None = None,
    destination_verifier: DestinationVerifier | None = None,
) -> Router:
    router = Router(name="drafts")
    personal_channels = publication_service is not None and destination_verifier is not None and destination is None
    publication_enabled = publication_service is not None and (destination is not None or personal_channels)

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
        series_help = (
            "\n\n/newseries создаст план серии из десяти постов. /series покажет сохранённые серии."
            if series_service is not None else ""
        )
        publication_help = (
            "\n\n/release покажет готовые черновики и их выпуски. "
            "Команда /release с номером откроет карточку черновика для правки и планирования."
            if publication_enabled else ""
        )
        if personal_channels:
            publication_help += "\n\n/channels позволяет подключить и отключить свой Telegram-канал."
        await message.answer(
            "Чтобы подготовить черновик поста, отправь /newpost. "
            "Бот спросит тему, аудиторию и объём и покажет задание перед запуском.\n\n"
            "/grounded запустит режим «По материалам» с проверкой черновика по исходным фрагментам.\n\n"
            "/drafts покажет сохранённые задания и черновики. /cancel отменит заполнение формы."
            + series_help + publication_help,
            reply_markup=channels_button() if personal_channels else None,
            parse_mode=None,
        )

    @router.message(Command("newpost", "grounded"))
    async def start_form(message: Message, state: FSMContext, command: CommandObject) -> None:
        remove_keyboard = await state.get_state() == ChannelForm.select.state
        await state.set_data({"request_id": str(uuid4()), "grounded": command.command == "grounded"})
        await state.set_state(DraftForm.topic)
        await message.answer(
            "Укажи тему поста.", reply_markup=ReplyKeyboardRemove() if remove_keyboard else None, parse_mode=None,
        )

    @router.message(Command("cancel"))
    async def cancel_form(message: Message, state: FSMContext) -> None:
        if await state.get_state() is None:
            await message.answer("Сейчас нет формы для отмены.", parse_mode=None)
            return
        data = await state.get_data()
        await state.clear()
        if any(key in data for key in ("channel_request_id", "channel_nonce")):
            await message.answer(
                "Подключение не изменено. Если ты уже выдал права боту в новом канале, "
                "их можно отозвать в настройках администраторов. Управление подключением - /channels.",
                reply_markup=ReplyKeyboardRemove(), parse_mode=None,
            )
            return
        if "publication_draft" in data:
            command = f"/release {data['publication_draft']}"
        elif "series_id" in data:
            command = "/series" if "materials_attempt" in data else "/newseries"
        else:
            command = "/grounded" if data.get("grounded") else "/newpost"
        await message.answer(f"Заполнение отменено. Чтобы начать снова, отправь {command}.", parse_mode=None)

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
            topic = shorten(" ".join(job.request.topic.split()), 60)
            number = f" №{job.draft_number}" if job.draft_number is not None else ""
            status = STATUS_TEXT[job.status] if job.series_id is None else f"Позиция №{job.series_number} в /series."
            lines.append(f"{position}. {topic}{number}\n{status}")
            row = [InlineKeyboardButton(
                text=f"Открыть {position}", callback_data=OpenDraft(request_id=job.id).pack()
            )]
            if job.series_id is None and job.status in RETRYABLE_STATUSES:
                row.append(_retry_button(job))
            rows.append(row)

        keyboard = InlineKeyboardMarkup(inline_keyboard=rows)
        await message.answer("\n\n".join(lines), reply_markup=keyboard, parse_mode=None)

    if personal_channels:
        register_channel_handlers(router, publication_service, destination_verifier)
    if publication_enabled:
        register_release_handlers(router, publication_service, destination)
    if series_service is not None:
        register_series_handlers(router, series_service, publication_enabled=publication_enabled)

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
        data = await state.get_data()
        try:
            min_chars, max_chars = parse_length(message.text or "")
            request = DraftRequest(data["topic"], data["audience"], min_chars, max_chars)
        except ValueError:
            await message.answer(RANGE_PROMPT, parse_mode=None)
            return

        data = await state.update_data(min_chars=request.min_chars, max_chars=request.max_chars)
        if data.get("grounded"):
            await state.update_data(fragments=[], facts=[])
            await state.set_state(DraftForm.fragments)
            await message.answer(FRAGMENTS_PROMPT, parse_mode=None)
            return
        await _show_confirmation(message, state, data, request)

    @router.message(StateFilter(DraftForm.fragments))
    async def enter_fragment(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        fragments = data["fragments"]
        if message.text == "/facts":
            if not fragments:
                await message.answer("Добавь хотя бы один исходный фрагмент через /source.", parse_mode=None)
                return
            await state.set_state(DraftForm.facts)
            await message.answer(FACTS_PROMPT, parse_mode=None)
            return

        try:
            fragment = parse_fragment(message.text or "", len(fragments))
        except ValueError as error:
            await message.answer(str(error), parse_mode=None)
            return
        fragments = list(fragments)
        fragments[fragment.number - 1:fragment.number] = [fragment.model_dump(mode="json")]
        await state.update_data(fragments=fragments)
        await message.answer(
            f"Фрагмент №{fragment.number} сохранён в форме. Продолжи или отправь /facts.", parse_mode=None,
        )

    @router.message(StateFilter(DraftForm.facts))
    async def enter_fact(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        if message.text == "/sources":
            await state.set_state(DraftForm.fragments)
            await message.answer(FRAGMENTS_PROMPT, parse_mode=None)
            return
        if message.text == "/done":
            await _show_confirmation(message, state, data, _make_request(data))
            return

        facts = data["facts"]
        try:
            fact = parse_fact(message.text or "", len(facts), len(data["fragments"]))
        except ValueError as error:
            await message.answer(str(error), parse_mode=None)
            return
        facts = list(facts)
        facts[fact.number - 1:fact.number] = [fact.model_dump(mode="json")]
        await state.update_data(facts=facts)
        await message.answer(
            f"Сведение №{fact.number} сохранено в форме. Продолжи или отправь /done.", parse_mode=None,
        )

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
                request = _make_request(data)
                job = await service.submit(request_id, editor_id, request)
            else:
                job = await service.get(editor_id, request_id)
        except RequestConflict:
            command = "/grounded" if data.get("grounded") else "/newpost"
            await bot.send_message(
                editor_id, f"Не удалось подтвердить задание. Начни заново командой {command}.", parse_mode=None,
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
                editor_id, "Эта форма уже закрыта. Новое задание можно начать командой /newpost или /grounded.",
                parse_mode=None,
            )
            return
        await _show_job(bot, editor_id, job, publication_enabled=publication_enabled)

    @router.callback_query(OpenDraft.filter())
    @router.callback_query(RetryDraft.filter())
    @router.callback_query(ViewMaterials.filter())
    @router.callback_query(ReviseMaterials.filter())
    async def show_draft(
        callback: CallbackQuery,
        callback_data: OpenDraft | RetryDraft | ViewMaterials | ReviseMaterials,
        bot: Bot,
        state: FSMContext,
    ) -> None:
        with suppress(TelegramAPIError):
            await callback.answer()
        editor_id = callback.from_user.id
        request_id = callback_data.request_id
        try:
            job = await service.get(editor_id, request_id)
            if (
                isinstance(callback_data, RetryDraft)
                and job is not None
                and job.series_id is None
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
        if job.series_id is not None:
            await bot.send_message(
                editor_id, "Эта позиция входит в серию. Открой её командой /series.", parse_mode=None,
            )
            return
        if isinstance(callback_data, (ViewMaterials, ReviseMaterials)):
            materials = job.request.materials
            if materials is None:
                await bot.send_message(editor_id, "Это задание было создано без исходных материалов.", parse_mode=None)
            elif isinstance(callback_data, ViewMaterials):
                await send_chunks(bot, editor_id, format_materials(materials))
            else:
                if await state.get_state() is not None:
                    await bot.send_message(editor_id, ACTIVE_FORM, parse_mode=None)
                    return
                await state.set_data({
                    "request_id": str(uuid4()),
                    "grounded": True,
                    "topic": job.request.topic,
                    "audience": job.request.audience,
                    "min_chars": job.request.min_chars,
                    "max_chars": job.request.max_chars,
                    "language": job.request.language,
                    **materials.model_dump(mode="json"),
                })
                await state.set_state(DraftForm.fragments)
                await bot.send_message(
                    editor_id, f"В новую форму перенесены исходные материалы.\n\n{FRAGMENTS_PROMPT}",
                    parse_mode=None,
                )
            return
        await _show_job(bot, editor_id, job, publication_enabled=publication_enabled)

    return router
