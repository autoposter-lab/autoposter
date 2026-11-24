import re

from aiogram import Bot
from aiogram.types import InlineKeyboardMarkup, LinkPreviewOptions

from src.application.models import MAX_TELEGRAM_CHARS, DraftJob, JobStatus

from .grounding import chunks, format_report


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
ACTIVE_FORM = "Уже открыта форма. Продолжи её или отправь /cancel."


def shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "…"


def parse_length(text: str) -> tuple[int, int]:
    length = re.fullmatch(r"\s*([0-9]{1,4})\s*[-–—]\s*([0-9]{1,4})\s*", text)
    if length is not None:
        minimum, maximum = map(int, length.groups())
        if 1 <= minimum <= maximum <= MAX_TELEGRAM_CHARS:
            return minimum, maximum
    raise ValueError(RANGE_PROMPT)


async def send_chunks(
    bot: Bot,
    editor_id: int,
    text: str,
    keyboard: InlineKeyboardMarkup | None = None,
    *,
    keyboard_after_text: bool = False,
) -> None:
    messages = list(chunks(text))
    keyboard_position = len(messages) - 1 if keyboard_after_text else 0
    for position, chunk in enumerate(messages):
        await bot.send_message(
            editor_id, chunk, reply_markup=keyboard if position == keyboard_position else None, parse_mode=None,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )


async def show_grounding_report(bot: Bot, editor_id: int, job: DraftJob) -> None:
    materials = job.request.materials
    if materials is None or job.status not in {JobStatus.READY, JobStatus.FAILED}:
        return
    report = next(
        (round_.report for round_ in reversed(job.grounding) if round_.validated and round_.report is not None),
        None,
    )
    if report is None:
        await bot.send_message(editor_id, "Проверенный отчёт недоступен.", parse_mode=None)
    else:
        await send_chunks(bot, editor_id, format_report(report, materials))
