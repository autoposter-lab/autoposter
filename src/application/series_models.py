from collections import defaultdict
from dataclasses import dataclass
from typing import Annotated, Self
from uuid import UUID

from pydantic import Field, model_validator

from src.application.grounding_models import GroundingModel, MaterialSet, NonEmptyText, PositiveNumber, SafeText
from src.application.models import MAX_TELEGRAM_CHARS, DraftJob, DraftRequest, JobStatus


SERIES_TOPIC_COUNT = 5
POSTS_PER_TOPIC = 2
SERIES_POST_COUNT = SERIES_TOPIC_COUNT * POSTS_PER_TOPIC


class SeriesProfile(GroundingModel):
    theme: NonEmptyText
    audience: NonEmptyText
    rules: SafeText = ""


class SeriesPostPlan(GroundingModel):
    number: PositiveNumber
    topic: NonEmptyText
    angle: NonEmptyText
    contribution: NonEmptyText
    materials: MaterialSet | None = None


class SeriesPlan(GroundingModel):
    profile: SeriesProfile
    min_chars: PositiveNumber
    max_chars: PositiveNumber
    posts: Annotated[tuple[SeriesPostPlan, ...], Field(min_length=SERIES_POST_COUNT, max_length=SERIES_POST_COUNT)]

    @model_validator(mode="after")
    def check_plan(self) -> Self:
        if not self.min_chars <= self.max_chars <= MAX_TELEGRAM_CHARS:
            raise ValueError(f"Укажи диапазон от 1 до {MAX_TELEGRAM_CHARS} символов.")

        angles_by_topic: dict[str, set[str]] = defaultdict(set)
        for number, post in enumerate(self.posts, 1):
            if post.number != number:
                raise ValueError(f"Пронумеруй позиции подряд от 1 до {SERIES_POST_COUNT}.")
            angles = angles_by_topic[post.topic.strip().casefold()]
            angle = post.angle.strip().casefold()
            if angle in angles:
                raise ValueError(f"Для темы «{post.topic}» укажи разные ракурсы.")
            angles.add(angle)

        if len(angles_by_topic) != SERIES_TOPIC_COUNT or any(
            len(angles) != POSTS_PER_TOPIC for angles in angles_by_topic.values()
        ):
            raise ValueError(f"Запланируй {SERIES_TOPIC_COUNT} тем, по {POSTS_PER_TOPIC} позиции на тему.")
        return self

    def request_for(self, post: SeriesPostPlan) -> DraftRequest:
        return DraftRequest(
            topic=post.topic,
            audience=self.profile.audience,
            min_chars=self.min_chars,
            max_chars=self.max_chars,
            materials=post.materials,
        )


class SeriesHistoryPost(GroundingModel):
    number: PositiveNumber
    version_id: PositiveNumber
    topic: NonEmptyText
    angle: NonEmptyText
    text: NonEmptyText


class SeriesContext(GroundingModel):
    profile: SeriesProfile
    number: PositiveNumber
    angle: NonEmptyText
    contribution: NonEmptyText
    history: tuple[SeriesHistoryPost, ...] = ()


@dataclass(frozen=True)
class SeriesPost:
    number: int
    angle: str
    contribution: str
    job: DraftJob


@dataclass(frozen=True)
class SeriesView:
    id: UUID
    editor_id: int
    profile: SeriesProfile
    posts: tuple[SeriesPost, ...]

    @property
    def first_unfinished(self) -> SeriesPost | None:
        return next((post for post in self.posts if post.job.status != JobStatus.READY), None)


@dataclass(frozen=True)
class SeriesSummary:
    id: UUID
    theme: str
    ready_count: int
