from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from src.application.grounding_models import GroundingReport, MaterialSet
from src.application.models import DraftRequest


class ReleaseStatus(StrEnum):
    SCHEDULED = "scheduled"
    SENDING = "sending"
    PUBLISHED = "published"
    CANCELLED = "cancelled"
    FAILED = "failed"
    UNKNOWN = "unknown"


class ReviewStatus(StrEnum):
    PENDING = "pending"
    CHECKING = "checking"
    PASSED = "passed"
    FAILED = "failed"


class DeliveryKind(StrEnum):
    SENT = "sent"
    RATE_LIMITED = "rate_limited"
    REJECTED = "rejected"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class DeliveryReceipt:
    channel_id: int
    message_id: int
    sent_at: datetime


@dataclass(frozen=True)
class DeliveryOutcome:
    kind: DeliveryKind
    receipt: DeliveryReceipt | None = None
    retry_after: int | None = None
    reason: str | None = None


@dataclass(frozen=True)
class DeliveryAttempt:
    id: int
    editor_id: int
    draft_number: int
    version_id: int
    text: str
    channel_id: int


@dataclass(frozen=True)
class DraftVersion:
    id: int
    number: int
    text: str
    review: ReviewStatus
    report: GroundingReport | None = None
    materials: MaterialSet | None = None
    review_error: str | None = None


@dataclass(frozen=True)
class Release:
    channel_id: int
    revision: int
    status: ReleaseStatus
    scheduled_at: datetime
    zone: str
    retry_at: datetime | None = None
    error: str | None = None
    sent_version_id: int | None = None
    message_id: int | None = None
    sent_at: datetime | None = None


@dataclass(frozen=True)
class ReleaseCard:
    draft_number: int
    editor_id: int
    topic: str
    version: DraftVersion
    release: Release | None = None


@dataclass(frozen=True)
class ReleaseChange:
    card: ReleaseCard | None
    applied: bool
    reason: str | None = None


@dataclass(frozen=True)
class ReviewTask:
    version_id: int
    request: DraftRequest
    text: str


@dataclass(frozen=True)
class ReviewResult:
    status: ReviewStatus
    report: GroundingReport | None = None
    reason: str | None = None


@dataclass(frozen=True)
class ChannelDestination:
    id: int
    title: str


class DestinationError(Exception):
    """Сообщение о недоступном канале, которое можно показать редактору."""
