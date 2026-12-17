from dataclasses import replace
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    MetaData,
    RowMapping,
    Table,
    Text,
    UniqueConstraint,
    Uuid,
    and_,
    func,
    insert,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB, insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from src.application.grounding_models import GroundingRound, MaterialSet
from src.application.models import DraftJob, DraftRequest, JobStatus, RequestConflict
from src.application.series_models import (
    SeriesContext,
    SeriesHistoryPost,
    SeriesPlan,
    SeriesPost,
    SeriesProfile,
    SeriesSummary,
    SeriesView,
)


metadata = MetaData()

draft_requests = Table(
    "draft_requests",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("editor_id", BigInteger, nullable=False),
    Column("topic", Text, nullable=False),
    Column("audience", Text, nullable=False),
    Column("language", Text, nullable=False),
    Column("min_chars", Integer, nullable=False),
    Column("max_chars", Integer, nullable=False),
    Column("materials", JSONB(none_as_null=True)),
    Column("current_attempt", Integer, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint(
        "min_chars >= 1 AND min_chars <= max_chars AND max_chars <= 4096",
        name="ck_draft_requests_length",
    ),
    ForeignKeyConstraint(
        ["id", "current_attempt"], ["draft_attempts.request_id", "draft_attempts.attempt"],
        name="fk_draft_requests_current_attempt", use_alter=True, deferrable=True, initially="DEFERRED",
    ),
    Index("ix_draft_requests_editor_created", "editor_id", "created_at", "id"),
)

draft_attempts = Table(
    "draft_attempts",
    metadata,
    Column("request_id", Uuid, ForeignKey("draft_requests.id"), primary_key=True),
    Column("attempt", Integer, primary_key=True),
    Column("status", Text, nullable=False),
    Column("error", Text),
    Column("grounding", JSONB(none_as_null=True)),
    Column("materials_override", JSONB(none_as_null=True)),
    Column("series_history_version_ids", JSONB(none_as_null=True)),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    CheckConstraint("attempt >= 1", name="ck_draft_attempts_number"),
    CheckConstraint(
        "status IN ('queued', 'running', 'ready', 'failed', 'interrupted')",
        name="ck_draft_attempts_status",
    ),
    Index("ix_draft_attempts_status_created", "status", "created_at", "request_id"),
)

drafts = Table(
    "drafts",
    metadata,
    Column("number", BigInteger, Identity(always=True), primary_key=True),
    Column("request_id", Uuid, ForeignKey("draft_requests.id"), nullable=False),
    UniqueConstraint("request_id", name="uq_drafts_request_id"),
)

draft_versions = Table(
    "draft_versions",
    metadata,
    Column("id", BigInteger, Identity(always=True), primary_key=True),
    Column("request_id", Uuid, ForeignKey("drafts.request_id"), nullable=False),
    Column("version", Integer, nullable=False),
    Column("attempt", Integer, nullable=False),
    Column("source", Text, nullable=False),
    Column("body", Text, nullable=False),
    Column("editor_id", BigInteger),
    Column("edited_at", DateTime(timezone=True)),
    Column("previous_version_id", BigInteger, ForeignKey("draft_versions.id")),
    Column("review_status", Text, nullable=False, server_default="passed"),
    Column("review_report", JSONB(none_as_null=True)),
    Column("review_error", Text),
    CheckConstraint("review_status IN ('pending','checking','passed','failed')", name="ck_draft_versions_review"),
    ForeignKeyConstraint(["request_id", "attempt"], ["draft_attempts.request_id", "draft_attempts.attempt"]),
    UniqueConstraint("request_id", "version", name="uq_draft_versions_request_version"),
    CheckConstraint("version >= 1", name="ck_draft_versions_number"),
)

channel_connections = Table(
    "channel_connections", metadata,
    Column("id", BigInteger(), Identity(always=True), primary_key=True),
    Column("editor_id", BigInteger(), nullable=False),
    Column("channel_id", BigInteger(), nullable=False),
    Column("title", Text(), nullable=False),
    Column("active", Boolean(), nullable=False, server_default=text("true")),
    CheckConstraint("editor_id > 0 AND channel_id < 0", name="ck_channel_connections_ids"),
    Index("uq_channel_connections_editor_active", "editor_id", unique=True, postgresql_where=text("active")),
    Index("uq_channel_connections_channel_active", "channel_id", unique=True, postgresql_where=text("active")),
)

releases = Table(
    "releases", metadata,
    Column("id", BigInteger(), Identity(always=True), primary_key=True),
    Column("draft_number", BigInteger(), ForeignKey("drafts.number"), nullable=False),
    Column("platform", Text(), nullable=False),
    Column("channel_id", BigInteger(), nullable=False),
    Column("connection_id", BigInteger(), ForeignKey("channel_connections.id")),
    Column("approved_version_id", BigInteger(), ForeignKey("draft_versions.id")),
    Column("revision", Integer(), nullable=False),
    Column("status", Text(), nullable=False),
    Column("scheduled_at", DateTime(timezone=True), nullable=False),
    Column("zone", Text(), nullable=False),
    Column("retry_at", DateTime(timezone=True)),
    Column("rate_limits", Integer(), nullable=False, server_default="0"),
    Column("error", Text()),
    Column("sent_version_id", BigInteger(), ForeignKey("draft_versions.id")),
    Column("message_id", BigInteger()),
    Column("sent_at", DateTime(timezone=True)),
    UniqueConstraint("draft_number", "platform", "channel_id", name="uq_releases_destination"),
    UniqueConstraint("channel_id", "message_id", name="uq_releases_channel_message"),
    CheckConstraint("status IN ('scheduled','sending','published','cancelled','failed','unknown')", name="ck_releases_status"),
    Index("ix_releases_due", "platform", "channel_id", "status", "scheduled_at"),
    Index(
        "uq_personal_release_draft", "draft_number", unique=True,
        postgresql_where=text("connection_id IS NOT NULL"),
    ),
)

delivery_attempts = Table(
    "delivery_attempts", metadata,
    Column("id", BigInteger(), Identity(always=True), primary_key=True),
    Column("release_id", BigInteger(), ForeignKey("releases.id"), nullable=False),
    Column("version_id", BigInteger(), ForeignKey("draft_versions.id"), nullable=False),
    Column("started_at", DateTime(timezone=True), nullable=False),
    Column("finished_at", DateTime(timezone=True)),
    Column("reconciled_at", DateTime(timezone=True)),
    Column("outcome", Text(), nullable=False),
    Column("reason", Text()),
    Column("retry_after", BigInteger()),
    CheckConstraint("outcome IN ('sending','sent','rate_limited','rejected','unknown','reconciled')", name="ck_delivery_attempts_outcome"),
    Index("ix_delivery_attempts_release", "release_id", "id"),
)

blog_series = Table(
    "blog_series",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("editor_id", BigInteger, nullable=False),
    Column("profile", JSONB, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Index("ix_blog_series_editor_created", "editor_id", "created_at", "id"),
)

series_posts = Table(
    "series_posts",
    metadata,
    Column("series_id", Uuid, ForeignKey("blog_series.id"), primary_key=True),
    Column("number", Integer, primary_key=True),
    Column("angle", Text, nullable=False),
    Column("contribution", Text, nullable=False),
    Column("request_id", Uuid, ForeignKey("draft_requests.id"), nullable=False),
    Column("accepted_version_id", BigInteger, ForeignKey("draft_versions.id")),
    UniqueConstraint("request_id", name="uq_series_posts_request_id"),
    CheckConstraint("number BETWEEN 1 AND 10", name="ck_series_posts_number"),
)

earlier_post = series_posts.alias("earlier_post")
has_unaccepted_predecessor = (
    select(earlier_post.c.number)
    .where(
        earlier_post.c.series_id == series_posts.c.series_id,
        earlier_post.c.number < series_posts.c.number,
        earlier_post.c.accepted_version_id.is_(None),
    )
    .correlate(series_posts)
    .exists()
)

current_attempt = and_(
    draft_attempts.c.request_id == draft_requests.c.id,
    draft_attempts.c.attempt == draft_requests.c.current_attempt,
)

current_jobs = (
    select(
        draft_requests.c.id,
        draft_requests.c.editor_id,
        draft_requests.c.topic,
        draft_requests.c.audience,
        draft_requests.c.min_chars,
        draft_requests.c.max_chars,
        draft_requests.c.language,
        draft_requests.c.materials,
        draft_attempts.c.materials_override,
        draft_attempts.c.attempt,
        draft_attempts.c.status,
        draft_attempts.c.error,
        draft_attempts.c.grounding,
        drafts.c.number.label("draft_number"),
        draft_versions.c.body,
        series_posts.c.series_id,
        series_posts.c.number.label("series_number"),
        series_posts.c.angle,
        series_posts.c.contribution,
    )
    .select_from(draft_requests.join(draft_attempts, current_attempt))
    .outerjoin(drafts, draft_requests.c.id == drafts.c.request_id)
    .outerjoin(draft_versions, and_(drafts.c.request_id == draft_versions.c.request_id, draft_versions.c.version == 1))
    .outerjoin(series_posts, draft_requests.c.id == series_posts.c.request_id)
)


def _request_values(request_id: UUID, editor_id: int, request: DraftRequest) -> dict:
    return {
        "id": request_id,
        "editor_id": editor_id,
        "topic": request.topic,
        "audience": request.audience,
        "language": request.language,
        "min_chars": request.min_chars,
        "max_chars": request.max_chars,
        "materials": request.materials.model_dump(mode="json") if request.materials is not None else None,
        "current_attempt": 1,
    }


def _to_request(row: RowMapping, *, use_override: bool) -> DraftRequest:
    materials = row["materials"]
    if use_override and row["materials_override"] is not None:
        materials = row["materials_override"]

    return DraftRequest(
        topic=row["topic"],
        audience=row["audience"],
        min_chars=row["min_chars"],
        max_chars=row["max_chars"],
        language=row["language"],
        materials=MaterialSet.model_validate(materials) if materials is not None else None,
    )


def _to_job(row: RowMapping) -> DraftJob:
    return DraftJob(
        id=row["id"],
        editor_id=row["editor_id"],
        request=_to_request(row, use_override=True),
        attempt=row["attempt"],
        status=JobStatus(row["status"]),
        draft_number=row["draft_number"],
        text=row["body"],
        error=row["error"],
        grounding=tuple(GroundingRound.model_validate(item) for item in (row["grounding"] or ())),
        series_id=row["series_id"],
        series_number=row["series_number"],
    )


def _to_series(rows: list[RowMapping]) -> SeriesView | None:
    if not rows:
        return None

    return SeriesView(
        id=rows[0]["series_id"],
        editor_id=rows[0]["editor_id"],
        profile=SeriesProfile.model_validate(rows[0]["profile"]),
        posts=tuple(
            SeriesPost(
                number=row["series_number"],
                angle=row["angle"],
                contribution=row["contribution"],
                job=_to_job(row),
            )
            for row in rows
        ),
    )


class PostgresDraftRepository:
    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    async def submit(self, request_id: UUID, editor_id: int, request: DraftRequest) -> DraftJob:
        statement = (
            pg_insert(draft_requests)
            .values(_request_values(request_id, editor_id, request))
            .on_conflict_do_nothing(index_elements=[draft_requests.c.id])
            .returning(draft_requests.c.id)
        )
        async with self.engine.begin() as connection:
            if await connection.scalar(statement) is not None:
                await self._insert_attempt(connection, request_id, 1)

            result = await connection.execute(current_jobs.where(draft_requests.c.id == request_id))
            row = result.mappings().one()
            if row["editor_id"] != editor_id or _to_request(row, use_override=False) != request:
                raise RequestConflict()
            return _to_job(row)

    async def submit_series(self, series_id: UUID, editor_id: int, plan: SeriesPlan) -> SeriesView:
        statement = (
            pg_insert(blog_series)
            .values(id=series_id, editor_id=editor_id, profile=plan.profile.model_dump(mode="json"))
            .on_conflict_do_nothing(index_elements=[blog_series.c.id])
            .returning(blog_series.c.id)
        )
        async with self.engine.begin() as connection:
            if await connection.scalar(statement) is not None:
                requests = []
                posts = []
                for post in plan.posts:
                    request_id = uuid4()
                    requests.append(_request_values(request_id, editor_id, plan.request_for(post)))
                    posts.append(
                        {
                            "series_id": series_id,
                            "number": post.number,
                            "angle": post.angle,
                            "contribution": post.contribution,
                            "request_id": request_id,
                        }
                    )

                await connection.execute(insert(draft_requests), requests)
                await connection.execute(
                    insert(draft_attempts),
                    [{"request_id": row["request_id"], "attempt": 1, "status": JobStatus.QUEUED} for row in posts],
                )
                await connection.execute(insert(series_posts), posts)

            rows = await self._series_rows(connection, editor_id, series_id)
            view = _to_series(rows)
            if view is None or view.profile != plan.profile or len(rows) != len(plan.posts):
                raise RequestConflict()

            for row, post in zip(rows, plan.posts, strict=True):
                if (
                    (row["series_number"], row["angle"], row["contribution"])
                    != (post.number, post.angle, post.contribution)
                    or _to_request(row, use_override=False) != plan.request_for(post)
                ):
                    raise RequestConflict()

            return view

    async def get_series(self, editor_id: int, series_id: UUID) -> SeriesView | None:
        async with self.engine.connect() as connection:
            return _to_series(await self._series_rows(connection, editor_id, series_id))

    async def list_series(self, editor_id: int, limit: int = 10) -> list[SeriesSummary]:
        statement = (
            select(blog_series.c.id, blog_series.c.profile, func.count(series_posts.c.accepted_version_id))
            .outerjoin(series_posts, blog_series.c.id == series_posts.c.series_id)
            .where(blog_series.c.editor_id == editor_id)
            .group_by(blog_series.c.id)
            .order_by(blog_series.c.created_at.desc(), blog_series.c.id.desc())
            .limit(limit)
        )
        async with self.engine.connect() as connection:
            return [
                SeriesSummary(id=series_id, theme=profile["theme"], ready_count=ready_count)
                for series_id, profile, ready_count in await connection.execute(statement)
            ]

    async def resume_series(
        self, editor_id: int, series_id: UUID, expected_number: int, expected_attempt: int,
    ) -> SeriesView | None:
        return await self._retry_series(editor_id, series_id, expected_number, expected_attempt)

    async def update_series_materials(
        self, editor_id: int, series_id: UUID, expected_number: int, expected_attempt: int, materials: MaterialSet,
    ) -> SeriesView | None:
        return await self._retry_series(
            editor_id, series_id, expected_number, expected_attempt, materials.model_dump(mode="json"),
        )

    async def get(self, editor_id: int, request_id: UUID) -> DraftJob | None:
        async with self.engine.connect() as connection:
            return await self._get(connection, editor_id, request_id)

    async def list_recent(self, editor_id: int, limit: int = 10) -> list[DraftJob]:
        statement = (
            current_jobs.where(draft_requests.c.editor_id == editor_id)
            .order_by(draft_requests.c.created_at.desc(), draft_requests.c.id.desc())
            .limit(limit)
        )
        async with self.engine.connect() as connection:
            result = await connection.execute(statement)
            return [_to_job(row) for row in result.mappings()]

    async def retry(self, editor_id: int, request_id: UUID) -> DraftJob | None:
        lock_request = (
            select(draft_requests.c.id)
            .where(draft_requests.c.id == request_id, draft_requests.c.editor_id == editor_id)
            .with_for_update()
        )
        async with self.engine.begin() as connection:
            if await connection.scalar(lock_request) is None:
                return None

            # Read the current attempt after taking the lock so concurrent retries see the new attempt.
            statement = current_jobs.add_columns(has_unaccepted_predecessor.label("blocked")).where(
                draft_requests.c.id == request_id,
            )
            row = (await connection.execute(statement)).mappings().one()
            job = _to_job(row)
            if row["blocked"] or job.status not in (JobStatus.INTERRUPTED, JobStatus.FAILED):
                return job

            await self._requeue(connection, request_id, job.attempt + 1, row["materials_override"])
            return await self._get(connection, editor_id, request_id)

    async def interrupt_running(self) -> None:
        async with self.engine.begin() as connection:
            await connection.execute(
                update(draft_attempts)
                .where(draft_attempts.c.status == JobStatus.RUNNING)
                .values(status=JobStatus.INTERRUPTED)
            )

    async def claim_next(self) -> DraftJob | None:
        statement = (
            select(
                draft_attempts.c.request_id,
                draft_attempts.c.attempt,
                draft_requests.c.editor_id,
                series_posts.c.series_id,
                series_posts.c.number,
                series_posts.c.angle,
                series_posts.c.contribution,
                blog_series.c.profile,
            )
            .select_from(draft_requests.join(draft_attempts, current_attempt))
            .outerjoin(series_posts, draft_requests.c.id == series_posts.c.request_id)
            .outerjoin(blog_series, series_posts.c.series_id == blog_series.c.id)
            .where(draft_attempts.c.status == JobStatus.QUEUED, ~has_unaccepted_predecessor)
            .order_by(draft_attempts.c.created_at, draft_attempts.c.request_id)
            .limit(1)
            .with_for_update(of=draft_attempts, skip_locked=True)
        )
        async with self.engine.begin() as connection:
            row = (await connection.execute(statement)).one_or_none()
            if row is None:
                return None

            context = None
            if row.series_id is not None:
                context = SeriesContext(
                    profile=SeriesProfile.model_validate(row.profile),
                    number=row.number,
                    angle=row.angle,
                    contribution=row.contribution,
                    history=await self._series_history(connection, row.series_id, row.number),
                )

            await connection.execute(
                update(draft_attempts)
                .where(draft_attempts.c.request_id == row.request_id, draft_attempts.c.attempt == row.attempt)
                .values(
                    status=JobStatus.RUNNING,
                    series_history_version_ids=[post.version_id for post in context.history] if context else None,
                )
            )
            job = await self._get(connection, row.editor_id, row.request_id)
            return replace(job, series_context=context) if job is not None and context is not None else job

    async def complete(
        self, job: DraftJob, text: str, *, grounding: tuple[GroundingRound, ...] = ()
    ) -> DraftJob | None:
        async with self.engine.begin() as connection:
            if not await self._finish_attempt(connection, job, JobStatus.READY, grounding=grounding):
                return None

            await connection.execute(insert(drafts).values(request_id=job.id))
            version_id = await connection.scalar(
                insert(draft_versions)
                .values(request_id=job.id, version=1, attempt=job.attempt, source="model", body=text)
                .returning(draft_versions.c.id)
            )
            if job.series_id is not None:
                await connection.execute(
                    update(series_posts).where(series_posts.c.request_id == job.id).values(accepted_version_id=version_id)
                )
            return await self._get(connection, job.editor_id, job.id)

    async def fail(
        self, job: DraftJob, reason: str, *, grounding: tuple[GroundingRound, ...] = ()
    ) -> DraftJob | None:
        async with self.engine.begin() as connection:
            if not await self._finish_attempt(connection, job, JobStatus.FAILED, reason, grounding=grounding):
                return None
            return await self._get(connection, job.editor_id, job.id)

    async def _get(self, connection: AsyncConnection, editor_id: int, request_id: UUID) -> DraftJob | None:
        statement = current_jobs.where(draft_requests.c.editor_id == editor_id, draft_requests.c.id == request_id)
        row = (await connection.execute(statement)).mappings().one_or_none()
        return _to_job(row) if row is not None else None

    async def _series_rows(self, connection: AsyncConnection, editor_id: int, series_id: UUID) -> list[RowMapping]:
        statement = (
            current_jobs.add_columns(blog_series.c.profile)
            .join(blog_series, series_posts.c.series_id == blog_series.c.id)
            .where(blog_series.c.editor_id == editor_id, blog_series.c.id == series_id)
            .order_by(series_posts.c.number)
        )
        return list((await connection.execute(statement)).mappings())

    async def _series_history(
        self, connection: AsyncConnection, series_id: UUID, number: int,
    ) -> tuple[SeriesHistoryPost, ...]:
        statement = (
            select(
                series_posts.c.number,
                draft_versions.c.id,
                draft_requests.c.topic,
                series_posts.c.angle,
                draft_versions.c.body,
            )
            .join(draft_requests, series_posts.c.request_id == draft_requests.c.id)
            .join(draft_versions, series_posts.c.accepted_version_id == draft_versions.c.id)
            .where(series_posts.c.series_id == series_id, series_posts.c.number < number)
            .order_by(series_posts.c.number)
        )
        return tuple(
            SeriesHistoryPost(number=index, version_id=version_id, topic=topic, angle=angle, text=body)
            for index, version_id, topic, angle, body in await connection.execute(statement)
        )

    async def _retry_series(
        self,
        editor_id: int,
        series_id: UUID,
        expected_number: int,
        expected_attempt: int,
        materials_override: dict | None = None,
    ) -> SeriesView | None:
        lock_request = (
            select(draft_requests.c.id)
            .join(series_posts, draft_requests.c.id == series_posts.c.request_id)
            .where(
                draft_requests.c.editor_id == editor_id,
                series_posts.c.series_id == series_id,
                series_posts.c.number == expected_number,
            )
            .with_for_update(of=draft_requests)
        )
        async with self.engine.begin() as connection:
            request_id = await connection.scalar(lock_request)
            # The same request lock serializes direct retries and callbacks for this position.
            rows = await self._series_rows(connection, editor_id, series_id)
            view = _to_series(rows)
            first = view.first_unfinished if view is not None else None
            if (
                first is None
                or first.job.id != request_id
                or first.job.attempt != expected_attempt
                or first.job.status not in (JobStatus.INTERRUPTED, JobStatus.FAILED)
            ):
                return view

            override = materials_override
            if override is None:
                override = rows[first.number - 1]["materials_override"]

            await self._requeue(connection, request_id, expected_attempt + 1, override)
            return _to_series(await self._series_rows(connection, editor_id, series_id))

    async def _requeue(self, connection: AsyncConnection, request_id: UUID, attempt: int, override: dict | None) -> None:
        await self._insert_attempt(connection, request_id, attempt, override)
        await connection.execute(
            update(draft_requests).where(draft_requests.c.id == request_id).values(current_attempt=attempt)
        )

    async def _insert_attempt(
        self, connection: AsyncConnection, request_id: UUID, attempt: int, override: dict | None = None,
    ) -> None:
        await connection.execute(
            insert(draft_attempts).values(
                request_id=request_id, attempt=attempt, status=JobStatus.QUEUED, materials_override=override,
            )
        )

    async def _finish_attempt(
        self,
        connection: AsyncConnection,
        job: DraftJob,
        status: JobStatus,
        error: str | None = None,
        *,
        grounding: tuple[GroundingRound, ...],
    ) -> bool:
        statement = (
            update(draft_attempts)
            .where(
                draft_attempts.c.request_id == job.id,
                draft_attempts.c.attempt == job.attempt,
                draft_attempts.c.status == JobStatus.RUNNING,
                current_attempt,
                draft_requests.c.editor_id == job.editor_id,
            )
            .values(
                status=status,
                error=error,
                grounding=[item.model_dump(mode="json") for item in grounding] or None,
            )
            .returning(draft_attempts.c.attempt)
        )
        return await connection.scalar(statement) is not None
