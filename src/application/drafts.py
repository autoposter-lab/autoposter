import asyncio
import logging
from collections.abc import Awaitable, Callable
from time import monotonic
from typing import Protocol
from uuid import UUID

from src.application.grounding import GroundingFailure, GroundingGenerator, generate_grounded
from src.application.grounding_models import GroundingRound
from src.application.models import (
    DraftJob,
    DraftRequest,
    GenerationError,
    GenerationResult,
    has_valid_length,
    normalize_draft,
)
from src.application.series_models import SeriesContext


logger = logging.getLogger(__name__)


class DraftRepository(Protocol):
    async def submit(self, request_id: UUID, editor_id: int, request: DraftRequest) -> DraftJob: ...
    async def get(self, editor_id: int, request_id: UUID) -> DraftJob | None: ...
    async def list_recent(self, editor_id: int) -> list[DraftJob]: ...
    async def retry(self, editor_id: int, request_id: UUID) -> DraftJob | None: ...
    async def claim_next(self) -> DraftJob | None: ...
    async def complete(
        self, job: DraftJob, text: str, *, grounding: tuple[GroundingRound, ...] = ()
    ) -> DraftJob | None: ...
    async def fail(
        self, job: DraftJob, reason: str, *, grounding: tuple[GroundingRound, ...] = ()
    ) -> DraftJob | None: ...


class DraftGenerator(Protocol):
    async def generate(
        self,
        request: DraftRequest,
        *,
        previous_text: str | None = None,
        series: SeriesContext | None = None,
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
        grounding: GroundingGenerator | None = None,
        series_prompt_version: str | None = None,
    ) -> None:
        self.repository = repository
        self.generator = generator
        self.notify = notify
        self.prompt_version = prompt_version
        self.model_name = model_name
        self.grounding = grounding
        self.series_prompt_version = series_prompt_version or prompt_version

    async def run(self) -> None:
        while True:
            if not await self.run_once():
                await asyncio.sleep(1)

    async def run_once(self) -> bool:
        job = await self.repository.claim_next()
        if job is None:
            return False

        saved = await self._process(job)

        if saved is not None:
            logger.info("draft_finished id=%s attempt=%s status=%s", saved.id, saved.attempt, saved.status)
            try:
                await self.notify(saved)
            except Exception as error:
                # Статус и текст уже сохранены. Повторно их можно открыть в боте.
                logger.warning("draft_notification_failed id=%s error=%s", saved.id, type(error).__name__)

        return True

    async def _process(self, job: DraftJob) -> DraftJob | None:
        if job.request.materials is not None:
            if self.grounding is None:
                return await self.repository.fail(job, "Проверка по материалам недоступна.")
            try:
                text, rounds = await generate_grounded(job.request, self.grounding, series=job.series_context)
            except GroundingFailure as error:
                return await self.repository.fail(job, str(error), grounding=error.rounds)
            return await self.repository.complete(job, text, grounding=rounds)

        try:
            text = await self._generate(job)
        except GenerationError as error:
            return await self.repository.fail(job, str(error))
        return await self.repository.complete(job, text)

    async def _generate(self, job: DraftJob) -> str:
        text = await self._generate_once(job)
        if has_valid_length(text, job.request):
            return text

        corrected = await self._generate_once(job, previous_text=text)
        if not has_valid_length(corrected, job.request):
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
            if job.series_context is not None:
                result = await self.generator.generate(
                    job.request, previous_text=previous_text, series=job.series_context,
                )
            elif previous_text is None:
                result = await self.generator.generate(job.request)
            else:
                result = await self.generator.generate(job.request, previous_text=previous_text)

            text = normalize_draft(result.text)
            if not text:
                raise GenerationError("Модель вернула пустой текст.")
            if "\x00" in text:
                raise GenerationError("Модель вернула текст с недопустимым символом.")

            outcome = "accepted" if has_valid_length(text, job.request) else "invalid_length"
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
                self.series_prompt_version if job.series_context is not None else self.prompt_version,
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
