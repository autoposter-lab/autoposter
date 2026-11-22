import asyncio
import logging
from collections.abc import Awaitable, Callable
from time import monotonic
from typing import Protocol
from uuid import UUID

from src.application.models import (
    MAX_TELEGRAM_CHARS,
    DraftJob,
    DraftRequest,
    GenerationError,
    GenerationResult,
)


logger = logging.getLogger(__name__)


class DraftRepository(Protocol):
    async def submit(self, request_id: UUID, editor_id: int, request: DraftRequest) -> DraftJob: ...
    async def get(self, editor_id: int, request_id: UUID) -> DraftJob | None: ...
    async def list_recent(self, editor_id: int) -> list[DraftJob]: ...
    async def retry(self, editor_id: int, request_id: UUID) -> DraftJob | None: ...
    async def claim_next(self) -> DraftJob | None: ...
    async def complete(self, job: DraftJob, text: str) -> DraftJob | None: ...
    async def fail(self, job: DraftJob, reason: str) -> DraftJob | None: ...


class DraftGenerator(Protocol):
    async def generate(
        self, request: DraftRequest, *, previous_text: str | None = None
    ) -> GenerationResult: ...


class DraftService:
    def __init__(self, repository: DraftRepository) -> None:
        self.repository = repository

    async def submit(self, request_id: UUID, editor_id: int, request: DraftRequest) -> DraftJob:
        return await self.repository.submit(request_id, editor_id, request)

    async def get(self, editor_id: int, request_id: UUID) -> DraftJob | None:
        return await self.repository.get(editor_id, request_id)

    async def list_recent(self, editor_id: int) -> list[DraftJob]:
        return await self.repository.list_recent(editor_id)

    async def retry(self, editor_id: int, request_id: UUID) -> DraftJob | None:
        return await self.repository.retry(editor_id, request_id)


class DraftWorker:
    def __init__(
        self,
        repository: DraftRepository,
        generator: DraftGenerator,
        notify: Callable[[DraftJob], Awaitable[None]],
        *,
        prompt_version: str,
        model_name: str,
    ) -> None:
        self.repository = repository
        self.generator = generator
        self.notify = notify
        self.prompt_version = prompt_version
        self.model_name = model_name

    async def run(self) -> None:
        while True:
            if not await self.run_once():
                await asyncio.sleep(1)

    async def run_once(self) -> bool:
        job = await self.repository.claim_next()
        if job is None:
            return False

        try:
            text = await self._generate(job)
        except GenerationError as error:
            saved = await self.repository.fail(job, str(error))
        else:
            saved = await self.repository.complete(job, text)

        if saved is not None:
            logger.info("draft_finished id=%s attempt=%s status=%s", saved.id, saved.attempt, saved.status)
            try:
                await self.notify(saved)
            except Exception as error:
                # Статус и текст уже сохранены. Повторно их можно открыть в боте.
                logger.warning("draft_notification_failed id=%s error=%s", saved.id, type(error).__name__)

        return True

    async def _generate(self, job: DraftJob) -> str:
        text = await self._generate_once(job)
        if _length_is_valid(text, job.request):
            return text

        corrected = await self._generate_once(job, previous_text=text)
        if not _length_is_valid(corrected, job.request):
            raise GenerationError(
                f"Модель вернула {len(corrected)} симв. "
                f"В задании указано {job.request.min_chars}–{job.request.max_chars} симв."
            )
        return corrected

    async def _generate_once(self, job: DraftJob, *, previous_text: str | None = None) -> str:
        started = monotonic()
        result = None
        outcome = "error"
        try:
            if previous_text is None:
                result = await self.generator.generate(job.request)
            else:
                result = await self.generator.generate(job.request, previous_text=previous_text)

            text = result.text.replace("\r\n", "\n").replace("\r", "\n").strip()
            if not text:
                raise GenerationError("Модель вернула пустой текст.")
            if "\x00" in text:
                raise GenerationError("Модель вернула текст с недопустимым символом.")

            outcome = "accepted" if _length_is_valid(text, job.request) else "invalid_length"
            return text
        except asyncio.CancelledError:
            outcome = "interrupted"
            raise
        finally:
            logger.info(
                "draft_model_call id=%s attempt=%s revision=%s template=%s language=%s "
                "min_chars=%s max_chars=%s model=%s response_model=%s input_tokens=%s output_tokens=%s "
                "duration_ms=%d outcome=%s",
                job.id,
                job.attempt,
                previous_text is not None,
                self.prompt_version,
                job.request.language,
                job.request.min_chars,
                job.request.max_chars,
                self.model_name,
                result.model if result is not None else None,
                result.input_tokens if result is not None else None,
                result.output_tokens if result is not None else None,
                round((monotonic() - started) * 1000),
                outcome,
            )


def _length_is_valid(text: str, request: DraftRequest) -> bool:
    length = len(text)
    return request.min_chars <= length <= request.max_chars and length <= MAX_TELEGRAM_CHARS
