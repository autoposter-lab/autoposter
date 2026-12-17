import logging
from contextlib import suppress
from enum import StrEnum
from uuid import UUID, uuid4

from aiogram import Bot, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, StateFilter
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from pydantic import ValidationError

from src.application.grounding_models import MaterialSet
from src.application.models import DraftJob, JobStatus, RequestConflict
from src.application.series import SeriesService
from src.application.series_models import (
    SERIES_POST_COUNT,
    SeriesPlan,
    SeriesPost,
    SeriesPostPlan,
    SeriesProfile,
    SeriesView,
)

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
from .grounding import FACTS_PROMPT, FRAGMENTS_PROMPT, _validation_message, format_materials, parse_fact, parse_fragment
from .publication import open_release_button


logger = logging.getLogger(__name__)

PLAN_PROMPT = (
    "Пришли 10 строк одним сообщением. Формат каждой строки\n"
    "1 | Тема | Ракурс | Что этот пост добавит\n\n"
    "Пронумеруй строки от 1 до 10. Укажи пять тем, каждую дважды с разными ракурсами."
)
MISSING_SERIES = "Серия не найдена. Актуальный список можно открыть командой /series."
MISSING_FORM = "Эта форма уже закрыта. Серии можно открыть командой /series."


class SeriesForm(StatesGroup):
    theme = State()
    audience = State()
    rules = State()
    length = State()
    positions = State()
    confirmation = State()
    fragments = State()
    facts = State()
    materials_confirmation = State()


class SeriesOperation(StrEnum):
    VIEW = "v"
    OPEN = "o"
    RESUME = "r"
    EDIT = "e"
    MATERIALS = "m"


class SeriesAction(CallbackData, prefix="series"):
    series_id: UUID
    action: SeriesOperation
    number: int = 0
    attempt: int = 0


class ConfirmSeries(CallbackData, prefix="series-new"):
    series_id: UUID
    revision: int


class ConfirmSeriesMaterials(CallbackData, prefix="series-save"):
    form_id: UUID


def _button(
    label: str, series_id: UUID, action: SeriesOperation = SeriesOperation.VIEW, number: int = 0, attempt: int = 0,
) -> InlineKeyboardButton:
    return InlineKeyboardButton(
        text=label,
        callback_data=SeriesAction(series_id=series_id, action=action, number=number, attempt=attempt).pack(),
    )


def _profile_text(profile: SeriesProfile) -> str:
    return (
        f"Тематика блога\n{profile.theme}\n\nАудитория\n{profile.audience}\n\n"
        f"Правила\n{profile.rules or 'Без правил'}"
    )


def _position_text(number: int, topic: str, angle: str, contribution: str) -> str:
    return f"{number}. {topic}\nРакурс — {angle}\nВклад — {contribution}"


def _parse_posts(text: str) -> list[SeriesPostPlan]:
    lines = text.strip().splitlines()
    if len(lines) != SERIES_POST_COUNT:
        raise ValueError(PLAN_PROMPT)

    posts = []
    for number, line in enumerate(lines, start=1):
        fields = [field.strip() for field in line.split("|", 3)]
        if len(fields) != 4 or fields[0] != str(number):
            raise ValueError(PLAN_PROMPT)
        _, topic, angle, contribution = fields
        posts.append(SeriesPostPlan(number=number, topic=topic, angle=angle, contribution=contribution))
    return posts


async def _show_preview(message: Message, state: FSMContext, plan: SeriesPlan) -> None:
    data = await state.get_data()
    revision = data.get("revision", 0) + 1
    await state.update_data(plan=plan.model_dump(mode="json"), revision=revision)
    await state.set_state(SeriesForm.confirmation)

    blocks = [
        f"Проверь план серии\n\n{_profile_text(plan.profile)}",
        f"Объём каждого поста от {plan.min_chars} до {plan.max_chars} символов с пробелами.",
    ]
    for post in plan.posts:
        text = _position_text(post.number, post.topic, post.angle, post.contribution)
        if post.materials is not None:
            text += f"\nФрагментов {len(post.materials.fragments)}. Обязательных сведений {len(post.materials.facts)}."
        blocks.append(text)
    blocks.append("Для добавления или изменения материалов позиции отправь /materials и номер, например /materials 6.")
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="Подтвердить серию",
        callback_data=ConfirmSeries(series_id=UUID(data["series_id"]), revision=revision).pack(),
    )]])
    await send_chunks(message.bot, message.chat.id, "\n\n".join(blocks), keyboard, keyboard_after_text=True)


async def _show_series(bot: Bot, editor_id: int, view: SeriesView | None) -> None:
    if view is None:
        await send_chunks(bot, editor_id, MISSING_SERIES)
        return

    first = view.first_unfinished
    blocked = first if first is not None and first.job.status in RETRYABLE_STATUSES else None
    ready_count = sum(post.job.status == JobStatus.READY for post in view.posts)
    request = view.posts[0].job.request
    blocks = [
        f"Серия. Готово {ready_count} из {len(view.posts)}.\n\n{_profile_text(view.profile)}",
        f"Объём каждого поста от {request.min_chars} до {request.max_chars} символов с пробелами.",
    ]
    open_buttons = []
    for post in view.posts:
        job = post.job
        status = STATUS_TEXT[job.status]
        if first is not None and post.number > first.number and job.status == JobStatus.QUEUED:
            status = "Ожидает предыдущую позицию."
        text = f"{_position_text(post.number, job.request.topic, post.angle, post.contribution)}\n{status}"
        if job.request.materials is not None:
            text += "\nЕсть исходные материалы."
        if post is blocked and job.error:
            text += f"\n{job.error}"
        blocks.append(text)

        if job.status == JobStatus.READY or post is blocked:
            open_buttons.append(_button(f"Открыть {post.number}", view.id, SeriesOperation.OPEN, post.number))

    rows = [open_buttons[index:index + 3] for index in range(0, len(open_buttons), 3)]
    if blocked is not None:
        rows.append([
            _button("Продолжить", view.id, SeriesOperation.RESUME, blocked.number, blocked.job.attempt),
            _button("Уточнить материалы", view.id, SeriesOperation.EDIT, blocked.number, blocked.job.attempt),
        ])
    keyboard = InlineKeyboardMarkup(inline_keyboard=rows) if rows else None
    await send_chunks(bot, editor_id, "\n\n".join(blocks), keyboard)


async def _show_post(
    bot: Bot, editor_id: int, view: SeriesView, post: SeriesPost, *, publication_enabled: bool,
) -> None:
    job = post.job
    rows = [[_button("Открыть серию", view.id)]]
    following = next((item for item in view.posts if item.number == post.number + 1), None)
    if following is not None and following.job.status == JobStatus.READY:
        rows[0].append(_button(f"Открыть {following.number}", view.id, SeriesOperation.OPEN, following.number))
    if job.request.materials is not None:
        rows.append([_button("Исходные материалы", view.id, SeriesOperation.MATERIALS, post.number)])
    if publication_enabled and job.status == JobStatus.READY and job.draft_number is not None:
        rows.append([open_release_button(job.draft_number)])

    text = f"Позиция №{post.number} в серии\n{job.request.topic}\n{STATUS_TEXT[job.status]}"
    if job.draft_number is not None:
        text += f" Черновик №{job.draft_number}."
    if job.error:
        text += f"\n{job.error}"
    await send_chunks(bot, editor_id, text, InlineKeyboardMarkup(inline_keyboard=rows))

    if job.status == JobStatus.READY and job.text is not None:
        await send_chunks(bot, editor_id, job.text)
    await show_grounding_report(bot, editor_id, job)


async def notify_series_result(
    bot: Bot, job: DraftJob, series_id: UUID, number: int, *, publication_enabled: bool = False,
) -> None:
    message = f"Серия, позиция №{number}. {STATUS_TEXT[job.status]}"
    rows = [[_button("Открыть серию", series_id)]]
    if job.status == JobStatus.READY or job.status in RETRYABLE_STATUSES:
        rows[0].append(_button(f"Открыть {number}", series_id, SeriesOperation.OPEN, number))
    if publication_enabled and job.status == JobStatus.READY and job.draft_number is not None:
        rows.append([open_release_button(job.draft_number)])
    await send_chunks(bot, job.editor_id, message, InlineKeyboardMarkup(inline_keyboard=rows))


async def _open_material_form(
    bot: Bot, editor_id: int, state: FSMContext, position: int, materials: MaterialSet | None,
) -> None:
    data = materials.model_dump(mode="json") if materials is not None else {"fragments": [], "facts": []}
    await state.update_data(**data)
    await state.set_state(SeriesForm.fragments)
    if materials is not None:
        await send_chunks(bot, editor_id, format_materials(materials))
    await send_chunks(bot, editor_id, f"Материалы для позиции №{position}.\n\n{FRAGMENTS_PROMPT}")


def register_series_handlers(router: Router, service: SeriesService, *, publication_enabled: bool = False) -> None:
    @router.message(Command("newseries"))
    async def start(message: Message, state: FSMContext) -> None:
        await state.set_data({"series_id": str(uuid4())})
        await state.set_state(SeriesForm.theme)
        await message.answer("Укажи тематику блога.", parse_mode=None)

    @router.message(Command("series"))
    async def list_series(message: Message) -> None:
        editor_id = message.chat.id
        try:
            summaries = await service.list_series(editor_id)
        except Exception as error:
            logger.warning("series_list_failed error=%s", type(error).__name__)
            await message.answer(TEMPORARY_ERROR, parse_mode=None)
            return
        if not summaries:
            await message.answer("Сохранённых серий пока нет. Создай серию командой /newseries.", parse_mode=None)
            return

        lines = ["Последние серии"]
        rows = []
        for number, summary in enumerate(summaries, 1):
            theme = shorten(" ".join(summary.theme.split()), 80)
            lines.append(f"{number}. {theme}. Готово {summary.ready_count} из {SERIES_POST_COUNT}.")
            rows.append([_button(f"Открыть серию {number}", summary.id)])
        await send_chunks(message.bot, editor_id, "\n\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows))

    @router.message(StateFilter(SeriesForm.theme, SeriesForm.audience, SeriesForm.rules))
    async def enter_profile(message: Message, state: FSMContext, raw_state: str) -> None:
        field, next_state, prompt = {
            SeriesForm.theme.state: ("theme", SeriesForm.audience, "Для кого этот блог? Опиши аудиторию."),
            SeriesForm.audience.state: (
                "audience", SeriesForm.rules, "Укажи редакционные правила блога или отправь /skip.",
            ),
            SeriesForm.rules.state: ("rules", SeriesForm.length, RANGE_PROMPT),
        }[raw_state]
        text = (message.text or "").strip()
        if not text or "\x00" in text:
            await message.answer("Введи непустой текст без недопустимых символов.", parse_mode=None)
            return
        if field == "rules" and text == "/skip":
            text = ""
        await state.update_data(**{field: text})
        await state.set_state(next_state)
        await message.answer(prompt, parse_mode=None)

    @router.message(StateFilter(SeriesForm.length))
    async def enter_length(message: Message, state: FSMContext) -> None:
        try:
            minimum, maximum = parse_length(message.text or "")
        except ValueError:
            await message.answer(RANGE_PROMPT, parse_mode=None)
            return
        await state.update_data(min_chars=minimum, max_chars=maximum)
        await state.set_state(SeriesForm.positions)
        await message.answer(PLAN_PROMPT, parse_mode=None)

    @router.message(StateFilter(SeriesForm.positions))
    async def enter_positions(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        try:
            profile = SeriesProfile(theme=data["theme"], audience=data["audience"], rules=data["rules"])
            posts = _parse_posts(message.text or "")
            plan = SeriesPlan(profile=profile, min_chars=data["min_chars"], max_chars=data["max_chars"], posts=posts)
        except ValidationError as error:
            await message.answer(_validation_message(error), parse_mode=None)
            return
        except ValueError as error:
            await message.answer(str(error), parse_mode=None)
            return
        await _show_preview(message, state, plan)

    @router.message(StateFilter(SeriesForm.confirmation), Command("materials"))
    async def start_materials(message: Message, command: CommandObject, state: FSMContext) -> None:
        data = await state.get_data()
        plan = SeriesPlan.model_validate(data["plan"])
        post = next((item for item in plan.posts if str(item.number) == (command.args or "").strip()), None)
        if post is None:
            await message.answer(
                f"Укажи номер позиции от 1 до {SERIES_POST_COUNT}. Например, /materials 6.", parse_mode=None,
            )
            return
        await state.update_data(materials_position=post.number)
        await _open_material_form(message.bot, message.chat.id, state, post.number, post.materials)

    @router.message(StateFilter(SeriesForm.fragments))
    async def enter_fragment(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        fragments = list(data["fragments"])
        if message.text == "/facts":
            if not fragments:
                await message.answer("Добавь хотя бы один исходный фрагмент через /source.", parse_mode=None)
                return
            await state.set_state(SeriesForm.facts)
            await message.answer(FACTS_PROMPT, parse_mode=None)
            return
        try:
            fragment = parse_fragment(message.text or "", len(fragments))
        except ValueError as error:
            await message.answer(str(error), parse_mode=None)
            return
        fragments[fragment.number - 1:fragment.number] = [fragment.model_dump(mode="json")]
        await state.update_data(fragments=fragments)
        await message.answer(
            f"Фрагмент №{fragment.number} сохранён в форме. Продолжи или отправь /facts.", parse_mode=None,
        )

    @router.message(StateFilter(SeriesForm.facts))
    async def enter_fact(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        if message.text == "/sources":
            await state.set_state(SeriesForm.fragments)
            await message.answer(FRAGMENTS_PROMPT, parse_mode=None)
            return
        if message.text == "/done":
            materials = MaterialSet.model_validate({"fragments": data["fragments"], "facts": data["facts"]})
            position = data["materials_position"]
            if "plan" in data:
                plan = SeriesPlan.model_validate(data["plan"])
                posts = list(plan.posts)
                posts[position - 1] = posts[position - 1].model_copy(update={"materials": materials})
                await _show_preview(message, state, plan.model_copy(update={"posts": tuple(posts)}))
            else:
                keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                    text="Сохранить материалы и продолжить",
                    callback_data=ConfirmSeriesMaterials(form_id=UUID(data["materials_form_id"])).pack(),
                )]])
                await state.set_state(SeriesForm.materials_confirmation)
                await send_chunks(
                    message.bot, message.chat.id,
                    f"Проверь материалы позиции №{position}. После подтверждения начнётся новая попытка.\n\n"
                    f"{format_materials(materials)}",
                    keyboard,
                    keyboard_after_text=True,
                )
            return

        facts = list(data["facts"])
        try:
            fact = parse_fact(message.text or "", len(facts), len(data["fragments"]))
        except ValueError as error:
            await message.answer(str(error), parse_mode=None)
            return
        facts[fact.number - 1:fact.number] = [fact.model_dump(mode="json")]
        await state.update_data(facts=facts)
        await message.answer(f"Сведение №{fact.number} сохранено в форме. Продолжи или отправь /done.", parse_mode=None)

    @router.callback_query(ConfirmSeries.filter())
    async def confirm(callback: CallbackQuery, callback_data: ConfirmSeries, state: FSMContext) -> None:
        with suppress(TelegramAPIError):
            await callback.answer()
        bot, editor_id = callback.bot, callback.from_user.id
        series_id = callback_data.series_id
        data = await state.get_data()
        is_pending = (
            await state.get_state() == SeriesForm.confirmation.state
            and data.get("series_id") == str(series_id)
            and data.get("revision") == callback_data.revision
        )
        try:
            if is_pending:
                view = await service.submit_series(series_id, editor_id, SeriesPlan.model_validate(data["plan"]))
            else:
                view = await service.get_series(editor_id, series_id)
        except RequestConflict:
            await send_chunks(bot, editor_id, "Не удалось подтвердить серию. Начни заново командой /newseries.")
            return
        except Exception as error:
            logger.warning("series_confirm_failed id=%s error=%s", series_id, type(error).__name__)
            await send_chunks(bot, editor_id, TEMPORARY_ERROR)
            return

        if is_pending:
            await state.clear()
        if view is None:
            await send_chunks(bot, editor_id, MISSING_FORM)
            return
        await _show_series(bot, editor_id, view)

    @router.callback_query(SeriesAction.filter())
    async def series_action(callback: CallbackQuery, callback_data: SeriesAction, state: FSMContext) -> None:
        with suppress(TelegramAPIError):
            await callback.answer()
        bot, editor_id = callback.bot, callback.from_user.id
        series_id, action = callback_data.series_id, callback_data.action
        number, attempt = callback_data.number, callback_data.attempt
        try:
            if action == SeriesOperation.RESUME:
                view = await service.resume_series(editor_id, series_id, number, attempt)
            else:
                view = await service.get_series(editor_id, series_id)
        except Exception as error:
            logger.warning("series_action_failed id=%s error=%s", series_id, type(error).__name__)
            await send_chunks(bot, editor_id, TEMPORARY_ERROR)
            return
        if view is None:
            await _show_series(bot, editor_id, view)
            return

        post = next((item for item in view.posts if item.number == number), None)
        if post is not None:
            blocked = post is view.first_unfinished and post.job.status in RETRYABLE_STATUSES
            can_open = post.job.status == JobStatus.READY or blocked
            if action == SeriesOperation.OPEN and can_open:
                await _show_post(bot, editor_id, view, post, publication_enabled=publication_enabled)
                return
            if action == SeriesOperation.MATERIALS and can_open and post.job.request.materials is not None:
                await send_chunks(bot, editor_id, format_materials(post.job.request.materials))
                return
            if action == SeriesOperation.EDIT and blocked and post.job.attempt == attempt:
                if await state.get_state() is not None:
                    await send_chunks(bot, editor_id, ACTIVE_FORM)
                    return
                await state.set_data({
                    "series_id": str(series_id), "materials_position": number, "materials_attempt": attempt,
                    "materials_form_id": str(uuid4()),
                })
                await _open_material_form(bot, editor_id, state, number, post.job.request.materials)
                return
        await _show_series(bot, editor_id, view)

    @router.callback_query(ConfirmSeriesMaterials.filter())
    async def confirm_materials(
        callback: CallbackQuery, callback_data: ConfirmSeriesMaterials, state: FSMContext,
    ) -> None:
        with suppress(TelegramAPIError):
            await callback.answer()
        bot, editor_id = callback.bot, callback.from_user.id
        data = await state.get_data()
        if (
            await state.get_state() != SeriesForm.materials_confirmation.state
            or data.get("materials_form_id") != str(callback_data.form_id)
        ):
            await send_chunks(bot, editor_id, MISSING_FORM)
            return

        series_id = UUID(data["series_id"])
        materials = MaterialSet.model_validate({"fragments": data["fragments"], "facts": data["facts"]})
        try:
            view = await service.update_series_materials(
                editor_id, series_id, data["materials_position"], data["materials_attempt"], materials,
            )
        except Exception as error:
            logger.warning("series_materials_failed id=%s error=%s", series_id, type(error).__name__)
            await send_chunks(bot, editor_id, TEMPORARY_ERROR)
            return
        await state.clear()
        await _show_series(bot, editor_id, view)
