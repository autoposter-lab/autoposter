from uuid import UUID

from sqlalchemy import (
    BigInteger,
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
    update,
)
from sqlalchemy.dialects.postgresql import JSONB, insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from src.application.grounding_models import GroundingRound, MaterialSet
from src.application.models import DraftJob, DraftRequest, JobStatus, RequestConflict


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
    ForeignKeyConstraint(["request_id", "attempt"], ["draft_attempts.request_id", "draft_attempts.attempt"]),
    UniqueConstraint("request_id", "version", name="uq_draft_versions_request_version"),
    CheckConstraint("version >= 1", name="ck_draft_versions_number"),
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
        draft_attempts.c.attempt,
        draft_attempts.c.status,
        draft_attempts.c.error,
        draft_attempts.c.grounding,
        drafts.c.number.label("draft_number"),
        draft_versions.c.body,
    )
    .select_from(draft_requests.join(draft_attempts, current_attempt))
    .outerjoin(drafts, draft_requests.c.id == drafts.c.request_id)
    .outerjoin(draft_versions, and_(drafts.c.request_id == draft_versions.c.request_id, draft_versions.c.version == 1))
)


def _to_job(row: RowMapping) -> DraftJob:
    materials = row["materials"]
    return DraftJob(
        id=row["id"],
        editor_id=row["editor_id"],
        request=DraftRequest(
            topic=row["topic"],
            audience=row["audience"],
            min_chars=row["min_chars"],
            max_chars=row["max_chars"],
            language=row["language"],
            materials=MaterialSet.model_validate(materials) if materials is not None else None,
        ),
        attempt=row["attempt"],
        status=JobStatus(row["status"]),
        draft_number=row["draft_number"],
        text=row["body"],
        error=row["error"],
        grounding=tuple(GroundingRound.model_validate(item) for item in (row["grounding"] or ())),
    )


class PostgresDraftRepository:
    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine

    async def submit(self, request_id: UUID, editor_id: int, request: DraftRequest) -> DraftJob:
        materials = request.materials.model_dump(mode="json") if request.materials is not None else None
        statement = (
            pg_insert(draft_requests)
            .values(
                id=request_id,
                editor_id=editor_id,
                topic=request.topic,
                audience=request.audience,
                language=request.language,
                min_chars=request.min_chars,
                max_chars=request.max_chars,
                materials=materials,
                current_attempt=1,
            )
            .on_conflict_do_nothing(index_elements=[draft_requests.c.id])
            .returning(draft_requests.c.id)
        )
        async with self.engine.begin() as connection:
            if await connection.scalar(statement) is not None:
                await self._insert_attempt(connection, request_id, 1)

            result = await connection.execute(current_jobs.where(draft_requests.c.id == request_id))
            job = _to_job(result.mappings().one())
            if job.editor_id != editor_id or job.request != request:
                raise RequestConflict()
            return job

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
            job = await self._get(connection, editor_id, request_id)
            if job is None or job.status not in (JobStatus.INTERRUPTED, JobStatus.FAILED):
                return job

            attempt = job.attempt + 1
            await self._insert_attempt(connection, request_id, attempt)
            await connection.execute(
                update(draft_requests).where(draft_requests.c.id == request_id).values(current_attempt=attempt)
            )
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
            select(draft_attempts.c.request_id, draft_attempts.c.attempt, draft_requests.c.editor_id)
            .select_from(draft_requests.join(draft_attempts, current_attempt))
            .where(draft_attempts.c.status == JobStatus.QUEUED)
            .order_by(draft_attempts.c.created_at, draft_attempts.c.request_id)
            .limit(1)
            .with_for_update(of=draft_attempts, skip_locked=True)
        )
        async with self.engine.begin() as connection:
            row = (await connection.execute(statement)).one_or_none()
            if row is None:
                return None

            await connection.execute(
                update(draft_attempts)
                .where(draft_attempts.c.request_id == row.request_id, draft_attempts.c.attempt == row.attempt)
                .values(status=JobStatus.RUNNING)
            )
            return await self._get(connection, row.editor_id, row.request_id)

    async def complete(
        self, job: DraftJob, text: str, *, grounding: tuple[GroundingRound, ...] = ()
    ) -> DraftJob | None:
        async with self.engine.begin() as connection:
            if not await self._finish_attempt(connection, job, JobStatus.READY, grounding=grounding):
                return None

            await connection.execute(insert(drafts).values(request_id=job.id))
            await connection.execute(
                insert(draft_versions).values(
                    request_id=job.id, version=1, attempt=job.attempt, source="model", body=text,
                )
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

    async def _insert_attempt(self, connection: AsyncConnection, request_id: UUID, attempt: int) -> None:
        await connection.execute(
            insert(draft_attempts).values(request_id=request_id, attempt=attempt, status=JobStatus.QUEUED)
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
