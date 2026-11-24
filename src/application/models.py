from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING
from uuid import UUID

from src.application.grounding_models import GroundingRound, MaterialSet

if TYPE_CHECKING:
    from src.application.series_models import SeriesContext


MAX_TELEGRAM_CHARS = 4096


@dataclass(frozen=True)
class DraftRequest:
    topic: str
    audience: str
    min_chars: int
    max_chars: int
    language: str = "ru"
    materials: MaterialSet | None = None

    def __post_init__(self) -> None:
        topic = self.topic.strip()
        audience = self.audience.strip()
        if not topic or not audience:
            raise ValueError("Укажи тему и аудиторию.")
        if "\x00" in topic or "\x00" in audience:
            raise ValueError("В теме или аудитории есть недопустимый символ.")
        if not 1 <= self.min_chars <= self.max_chars <= MAX_TELEGRAM_CHARS:
            raise ValueError(f"Укажи диапазон от 1 до {MAX_TELEGRAM_CHARS} символов.")

        object.__setattr__(self, "topic", topic)
        object.__setattr__(self, "audience", audience)


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    READY = "ready"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


@dataclass(frozen=True)
class DraftJob:
    id: UUID
    editor_id: int
    request: DraftRequest
    attempt: int
    status: JobStatus
    draft_number: int | None = None
    text: str | None = None
    error: str | None = None
    grounding: tuple[GroundingRound, ...] = ()
    series_id: UUID | None = None
    series_number: int | None = None
    series_context: SeriesContext | None = None


@dataclass(frozen=True)
class GenerationResult:
    text: str
    model: str
    input_tokens: int | None = None
    output_tokens: int | None = None


class GenerationError(Exception):
    """Ошибка генерации с сообщением, которое можно показать редактору."""


class RequestConflict(Exception):
    """С этим идентификатором уже сохранено другое задание."""


def normalize_draft(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def has_valid_length(text: str, request: DraftRequest) -> bool:
    length = len(text)
    return request.min_chars <= length <= request.max_chars and length <= MAX_TELEGRAM_CHARS
