import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from src.application.grounding import has_supported_claims, validate_evidence
from src.application.grounding_models import GroundingReport
from src.application.models import DraftRequest, GenerationError
from src.application.publication_models import (
    ChannelDestination,
    DeliveryAttempt,
    DeliveryKind,
    DeliveryOutcome,
    DeliveryReceipt,
    ReleaseCard,
    ReleaseChange,
    ReviewResult,
    ReviewStatus,
    ReviewTask,
)


logger = logging.getLogger(__name__)


class PublicationService(Protocol):
    async def get_destination(self, editor_id: int) -> ChannelDestination | None: ...
    async def connect_destination(self, editor_id: int, destination: ChannelDestination) -> bool: ...
    async def disconnect_destination(self, editor_id: int, channel_id: int) -> bool: ...
    async def list_cards(self, editor_id: int) -> list[ReleaseCard]: ...
    async def get_card(self, editor_id: int, draft_number: int) -> ReleaseCard | None: ...
    async def edit(self, editor_id: int, draft_number: int, version_id: int, text: str) -> ReleaseChange: ...
    async def schedule(
        self, editor_id: int, draft_number: int, version_id: int, revision: int,
        when: datetime, zone: str, now: datetime, *, channel_id: int | None = None,
    ) -> ReleaseChange: ...
    async def cancel(self, editor_id: int, draft_number: int, version_id: int, revision: int) -> ReleaseChange: ...
    async def retry(
        self, editor_id: int, draft_number: int, version_id: int, revision: int, now: datetime,
        *, channel_id: int | None = None,
    ) -> ReleaseChange: ...
    async def reconcile(
        self, editor_id: int, draft_number: int, revision: int, receipt: DeliveryReceipt, text: str,
    ) -> ReleaseChange: ...


class DestinationVerifier(Protocol):
    async def verify_destination(
        self, channel_id: int | None = None, *, editor_id: int | None = None,
    ) -> ChannelDestination: ...


class PublicationQueue(Protocol):
    async def claim_due(self, now: datetime) -> DeliveryAttempt | ReleaseCard | None: ...
    async def finish_delivery(
        self, attempt: DeliveryAttempt, outcome: DeliveryOutcome, now: datetime,
    ) -> ReleaseCard | None: ...


class ReviewQueue(Protocol):
    async def claim_review(self) -> ReviewTask | None: ...
    async def finish_review(self, task: ReviewTask, result: ReviewResult) -> None: ...


class ChannelPublisher(Protocol):
    async def deliver(self, attempt: DeliveryAttempt) -> DeliveryOutcome: ...


class EvidenceVerifier(Protocol):
    async def verify(self, request: DraftRequest, text: str) -> GroundingReport: ...


def parse_local_time(value: str) -> tuple[datetime, str]:
    parts = value.split()
    if len(parts) not in (3, 4):
        raise ValueError("Укажи дату, время и зону. Например, 2026-11-23 18:30 Europe/Moscow.")
    date, time, zone, *specified_offset = parts

    try:
        local = datetime.strptime(f"{date} {time}", "%Y-%m-%d %H:%M")
    except ValueError:
        raise ValueError("Укажи дату и время в формате ГГГГ-ММ-ДД ЧЧ:ММ.") from None
    try:
        timezone = ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("Укажи существующий часовой пояс, например Europe/Moscow.") from None

    # Переход на летнее время может пропустить локальный час, а возврат повторяет его.
    # Проверяем оба варианта, переводя момент обратно в исходную зону.
    candidates = {}
    try:
        for fold in (0, 1):
            zoned = local.replace(tzinfo=timezone, fold=fold)
            instant = zoned.astimezone(UTC)
            if instant.astimezone(timezone).replace(tzinfo=None) == local:
                candidates[instant] = zoned.utcoffset()
    except OverflowError:
        raise ValueError("Укажи дату из поддерживаемого диапазона.") from None

    if not candidates:
        raise ValueError("Такого местного времени нет из-за перевода часов. Выбери другое время.")
    if not specified_offset and len(candidates) == 1:
        return next(iter(candidates)), zone
    if specified_offset:
        offset = _parse_offset(specified_offset[0])
        for instant, actual_offset in candidates.items():
            if actual_offset == offset:
                return instant, zone
        raise ValueError("Указанное смещение не подходит для этой даты и зоны.")

    raise ValueError("Это время встречается дважды. Добавь смещение, например +02:00 или +01:00.")


def _parse_offset(value: str) -> timedelta:
    match = re.fullmatch(r"([+-])([0-9]{2}):([0-9]{2})", value)
    if match is None or int(match[2]) >= 24 or int(match[3]) >= 60:
        raise ValueError("Укажи смещение в формате +03:00 или -04:00.")
    offset = timedelta(hours=int(match[2]), minutes=int(match[3]))
    return -offset if match[1] == "-" else offset


def utc_now() -> datetime:
    return datetime.now(UTC)


class PublicationWorker:
    def __init__(
        self,
        repository: PublicationQueue,
        publisher: ChannelPublisher,
        notify: Callable[[ReleaseCard], Awaitable[None]],
        *,
        poll_seconds: float = 1,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.repository = repository
        self.publisher = publisher
        self.notify = notify
        self.poll_seconds = poll_seconds
        self.clock = clock

    async def run(self) -> None:
        while True:
            if not await self.run_once():
                await asyncio.sleep(self.poll_seconds)

    async def run_once(self) -> bool:
        claimed = await self.repository.claim_due(self.clock())
        if claimed is None:
            return False

        if isinstance(claimed, DeliveryAttempt):
            try:
                outcome = await self.publisher.deliver(claimed)
            except Exception as error:
                logger.warning("publication_transport_error attempt=%s type=%s", claimed.id, type(error).__name__)
                outcome = DeliveryOutcome(DeliveryKind.UNKNOWN, reason="Telegram не подтвердил отправку.")
            card = await self.repository.finish_delivery(claimed, outcome, self.clock())
        else:
            card = claimed

        if card is not None:
            try:
                await self.notify(card)
            except Exception as error:
                logger.warning(
                    "publication_notification_failed draft=%s type=%s", card.draft_number, type(error).__name__,
                )
        return True


class ReviewWorker:
    def __init__(self, repository: ReviewQueue, verifier: EvidenceVerifier) -> None:
        self.repository = repository
        self.verifier = verifier

    async def run(self) -> None:
        while True:
            if not await self.run_once():
                await asyncio.sleep(1)

    async def run_once(self) -> bool:
        task = await self.repository.claim_review()
        if task is None:
            return False

        result = await self._review(task)
        await self.repository.finish_review(task, result)
        return True

    async def _review(self, task: ReviewTask) -> ReviewResult:
        materials = task.request.materials
        if materials is None:
            return ReviewResult(ReviewStatus.FAILED, reason="Исходные материалы недоступны.")
        try:
            report = await self.verifier.verify(task.request, task.text)
            validate_evidence(report, materials, task.text)
        except GenerationError as error:
            return ReviewResult(ReviewStatus.FAILED, reason=str(error))

        if has_supported_claims(report):
            return ReviewResult(ReviewStatus.PASSED, report=report)
        return ReviewResult(
            ReviewStatus.FAILED,
            report=report,
            reason="Проверь утверждения и обязательные сведения по отчёту.",
        )
