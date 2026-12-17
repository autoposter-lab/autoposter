"""PostgreSQL storage for editorial versions and Telegram deliveries."""

from datetime import datetime, timedelta

from sqlalchemy import RowMapping, and_, func, insert, or_, select, true, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from src.application.grounding_models import GroundingReport
from src.application.models import has_valid_length, normalize_draft
from src.application.publication_models import (
    ChannelDestination,
    DeliveryAttempt,
    DeliveryKind,
    DeliveryOutcome,
    DeliveryReceipt,
    DraftVersion,
    Release,
    ReleaseCard,
    ReleaseChange,
    ReleaseStatus,
    ReviewResult,
    ReviewStatus,
    ReviewTask,
)
from src.repository.postgres import (
    _to_request,
    channel_connections,
    delivery_attempts,
    draft_attempts,
    draft_requests,
    draft_versions,
    drafts,
    releases,
)


STALE = "Карточка изменилась. Открой актуальную версию."
BLOCKED = "В текущем состоянии изменить выпуск нельзя."
UNKNOWN_REASON = "Подтверждение отправки не получено. Проверь сообщение в канале."
CHANNEL_CHANGED = "Подключение канала изменилось. Для нового выпуска создай новый черновик."
CHANNEL_REQUIRED = "Выбери подключённый канал и подтверди выпуск ещё раз."
APPROVAL_REQUIRED = "Версия черновика изменилась после согласования. Подтверди выпуск заново."
MAX_AUTOMATIC_RETRIES = 3

latest = (
    select(draft_versions)
    .where(draft_versions.c.request_id == drafts.c.request_id)
    .order_by(draft_versions.c.version.desc())
    .limit(1)
    .correlate(drafts)
    .lateral("latest")
)


def _card(row: RowMapping) -> ReleaseCard:
    report = row["review_report"]
    # Для результата генерации отчёт хранится вместе с последним проверенным вариантом.
    if row["version"] == 1 and row["grounding"]:
        last_round = row["grounding"][-1]
        if last_round["validated"]:
            report = last_round["report"]

    version = DraftVersion(
        id=row["version_id"],
        number=row["version"],
        text=row["body"],
        review=ReviewStatus(row["review_status"]),
        report=GroundingReport.model_validate(report) if report is not None else None,
        materials=_to_request(row, use_override=True).materials,
        review_error=row["review_error"],
    )
    release = None
    if row["id"] is not None:
        release = Release(
            channel_id=row["channel_id"],
            revision=row["revision"],
            status=ReleaseStatus(row["status"]),
            scheduled_at=row["scheduled_at"],
            zone=row["zone"],
            retry_at=row["retry_at"],
            error=row["error"],
            sent_version_id=row["sent_version_id"],
            message_id=row["message_id"],
            sent_at=row["sent_at"],
        )
    return ReleaseCard(row["number"], row["editor_id"], row["topic"], version, release)


def _guard(row, version_id=None, revision=None) -> ReleaseChange | None:
    if row is None:
        return ReleaseChange(None, False, "Черновик не найден.")
    if (version_id is not None and version_id != row["version_id"]) or (
        revision is not None and revision != (row["revision"] or 0)
    ):
        return ReleaseChange(_card(row), False, STALE)
    return None


def _valid_receipt(receipt: DeliveryReceipt | None, channel_id: int) -> bool:
    return (
        receipt is not None
        and receipt.channel_id == channel_id
        and receipt.message_id > 0
        and receipt.sent_at.utcoffset() is not None
    )


class PostgresPublicationRepository:
    def __init__(self, engine: AsyncEngine, channel_id: int | None) -> None:
        self.engine = engine
        self.channel_id = channel_id
        if channel_id is None:
            connection_scope = releases.c.connection_id.is_not(None)
        else:
            connection_scope = and_(releases.c.connection_id.is_(None), releases.c.channel_id == channel_id)
        self.destination = and_(releases.c.platform == "telegram", connection_scope)
        self.rows = (
            select(
                drafts.c.number,
                drafts.c.request_id,
                draft_requests.c.editor_id,
                draft_requests.c.topic,
                draft_requests.c.audience,
                draft_requests.c.language,
                draft_requests.c.min_chars,
                draft_requests.c.max_chars,
                draft_requests.c.materials,
                draft_attempts.c.grounding,
                draft_attempts.c.materials_override,
                latest.c.id.label("version_id"),
                latest.c.version,
                latest.c.body,
                latest.c.attempt,
                latest.c.review_status,
                latest.c.review_report,
                latest.c.review_error,
                releases,
            )
            .select_from(drafts.join(draft_requests, drafts.c.request_id == draft_requests.c.id))
            .join(latest, true())
            .join(
                draft_attempts,
                and_(
                    draft_attempts.c.request_id == drafts.c.request_id,
                    draft_attempts.c.attempt == latest.c.attempt,
                ),
            )
            .outerjoin(releases, and_(releases.c.draft_number == drafts.c.number, self.destination))
        )

    async def _lock_editor(self, conn: AsyncConnection, editor_id: int) -> None:
        # Подключение может отсутствовать, поэтому блокировка строки не покрывает первое подключение.
        if self.channel_id is None:
            await conn.execute(select(func.pg_advisory_xact_lock(editor_id)))

    async def _connection(self, conn: AsyncConnection, editor_id: int) -> RowMapping | None:
        query = select(channel_connections).where(
            channel_connections.c.editor_id == editor_id,
            channel_connections.c.active,
        )
        return (await conn.execute(query)).mappings().one_or_none()

    async def get_destination(self, editor_id: int) -> ChannelDestination | None:
        if self.channel_id is not None:
            return None
        async with self.engine.connect() as conn:
            connection = await self._connection(conn, editor_id)
            if connection is None:
                return None
            return ChannelDestination(connection["channel_id"], connection["title"])

    async def _lock_connections(self, conn: AsyncConnection, editor_id: int) -> None:
        # Подключения разных редакторов меняются последовательно, чтобы исключить встречный обмен каналами.
        await conn.execute(select(func.pg_advisory_xact_lock(-1)))
        await self._lock_editor(conn, editor_id)

    async def _deactivate(self, conn: AsyncConnection, connection: RowMapping) -> bool:
        connection_id = connection["id"]
        sending = await conn.scalar(
            select(releases.c.id).where(
                releases.c.connection_id == connection_id, releases.c.status == ReleaseStatus.SENDING
            ).limit(1)
        )
        if sending is not None:
            return False
        await conn.execute(
            update(releases)
            .where(
                releases.c.connection_id == connection_id,
                releases.c.status.in_((ReleaseStatus.SCHEDULED, ReleaseStatus.FAILED)),
            )
            .values(
                status=ReleaseStatus.CANCELLED, revision=releases.c.revision + 1,
                retry_at=None, error=CHANNEL_CHANGED,
            )
        )
        await conn.execute(
            update(channel_connections).where(channel_connections.c.id == connection_id).values(active=False)
        )
        return True

    async def connect_destination(self, editor_id: int, destination: ChannelDestination) -> bool:
        if self.channel_id is not None or editor_id <= 0 or destination.id >= 0 or not destination.title:
            return False
        async with self.engine.begin() as conn:
            await self._lock_connections(conn, editor_id)
            current = await self._connection(conn, editor_id)
            conflict = await conn.scalar(
                select(channel_connections.c.id).where(
                    channel_connections.c.channel_id == destination.id,
                    channel_connections.c.editor_id != editor_id,
                    channel_connections.c.active,
                )
            )
            if conflict is not None:
                return False
            if current is not None:
                if current["channel_id"] == destination.id:
                    await conn.execute(
                        update(channel_connections)
                        .where(channel_connections.c.id == current["id"])
                        .values(title=destination.title)
                    )
                    return True
                if not await self._deactivate(conn, current):
                    return False
            await conn.execute(
                insert(channel_connections).values(
                    editor_id=editor_id, channel_id=destination.id, title=destination.title,
                )
            )
            return True

    async def disconnect_destination(self, editor_id: int, channel_id: int) -> bool:
        if self.channel_id is not None or editor_id <= 0:
            return False
        async with self.engine.begin() as conn:
            await self._lock_connections(conn, editor_id)
            current = await self._connection(conn, editor_id)
            return (
                current is not None
                and current["channel_id"] == channel_id
                and await self._deactivate(conn, current)
            )

    async def _schedule_destination(
        self, conn: AsyncConnection, row: RowMapping, channel_id: int | None,
    ) -> tuple[int, int | None] | str:
        if self.channel_id is not None:
            if channel_id is not None and channel_id != self.channel_id:
                return CHANNEL_REQUIRED
            return self.channel_id, None
        connection = await self._connection(conn, row["editor_id"])
        if connection is None or channel_id != connection["channel_id"]:
            return CHANNEL_REQUIRED
        if row["id"] is not None and row["connection_id"] != connection["id"]:
            return CHANNEL_CHANGED
        return connection["channel_id"], connection["id"]

    async def _other_mode_release(self, conn: AsyncConnection, row: RowMapping) -> bool:
        other_mode = (
            releases.c.connection_id.is_(None) if self.channel_id is None else releases.c.connection_id.is_not(None)
        )
        return await conn.scalar(
            select(releases.c.id)
            .where(releases.c.draft_number == row["number"], releases.c.platform == "telegram", other_mode)
            .limit(1)
        ) is not None

    async def _row(self, conn, editor_id, draft_number):
        query = self.rows.where(drafts.c.number == draft_number, draft_requests.c.editor_id == editor_id)
        return (await conn.execute(query)).mappings().one_or_none()

    async def _lock_release(self, conn: AsyncConnection, draft_number: int) -> None:
        await conn.execute(
            select(releases.c.id)
            .where(
                releases.c.draft_number == draft_number,
                self.destination,
            )
            .with_for_update()
        )

    async def _locked(self, conn, editor_id, draft_number):
        # Все изменения выпуска сначала блокируют черновик, в том числе при первом назначении срока.
        await self._lock_editor(conn, editor_id)
        owned = (
            select(drafts.c.number)
            .join(draft_requests)
            .where(
                drafts.c.number == draft_number,
                draft_requests.c.editor_id == editor_id,
            )
            .with_for_update(of=drafts)
        )
        if await conn.scalar(owned) is None:
            return None
        await self._lock_release(conn, draft_number)
        return await self._row(conn, editor_id, draft_number)

    async def list_cards(self, editor_id: int) -> list[ReleaseCard]:
        async with self.engine.connect() as conn:
            result = await conn.execute(
                self.rows.where(draft_requests.c.editor_id == editor_id).order_by(drafts.c.number.desc())
            )
            return [_card(row) for row in result.mappings()]

    async def get_card(self, editor_id: int, draft_number: int) -> ReleaseCard | None:
        async with self.engine.connect() as conn:
            row = await self._row(conn, editor_id, draft_number)
            return _card(row) if row is not None else None

    async def _updated(self, conn, row):
        return _card(await self._row(conn, row["editor_id"], row["number"]))

    async def _change_release(self, conn, row, status, **values):
        await conn.execute(
            update(releases)
            .where(releases.c.id == row["id"])
            .values(
                revision=row["revision"] + 1,
                status=status,
                **values,
            )
        )

    async def edit(self, editor_id: int, draft_number: int, version_id: int, text: str) -> ReleaseChange:
        async with self.engine.begin() as conn:
            row = await self._locked(conn, editor_id, draft_number)
            if problem := _guard(row, version_id):
                return problem
            request = _to_request(row, use_override=True)
            body = normalize_draft(text)
            if not has_valid_length(body, request):
                return ReleaseChange(
                    _card(row),
                    False,
                    f"Нужен текст длиной от {request.min_chars} до {request.max_chars} символов.",
                )
            if "\x00" in body or any(0xD800 <= ord(char) <= 0xDFFF for char in body):
                return ReleaseChange(_card(row), False, "Текст содержит недопустимый символ.")
            await conn.execute(
                insert(draft_versions).values(
                    request_id=row["request_id"],
                    version=row["version"] + 1,
                    previous_version_id=version_id,
                    editor_id=editor_id,
                    edited_at=func.now(),
                    attempt=row["attempt"],
                    source="editor",
                    body=body,
                    review_status=ReviewStatus.PENDING if request.materials else ReviewStatus.PASSED,
                )
            )
            return ReleaseChange(await self._updated(conn, row), True)

    async def schedule(
        self,
        editor_id: int,
        draft_number: int,
        version_id: int,
        revision: int,
        when: datetime,
        zone: str,
        now: datetime,
        *,
        channel_id: int | None = None,
    ) -> ReleaseChange:
        async with self.engine.begin() as conn:
            row = await self._locked(conn, editor_id, draft_number)
            if problem := _guard(row, version_id, revision):
                return problem
            if when <= now:
                return ReleaseChange(_card(row), False, "Назначь время в будущем.")
            if row["status"] not in (None, ReleaseStatus.SCHEDULED, ReleaseStatus.CANCELLED, ReleaseStatus.FAILED):
                return ReleaseChange(_card(row), False, BLOCKED)
            destination = await self._schedule_destination(conn, row, channel_id)
            if isinstance(destination, str):
                return ReleaseChange(_card(row), False, destination)
            target, connection_id = destination
            if row["id"] is None:
                if await self._other_mode_release(conn, row):
                    return ReleaseChange(
                        _card(row), False, "У черновика есть выпуск в другом режиме. Создай новый черновик."
                    )
                await conn.execute(
                    insert(releases).values(
                        draft_number=draft_number,
                        platform="telegram",
                        channel_id=target,
                        connection_id=connection_id,
                        approved_version_id=version_id if connection_id is not None else None,
                        revision=1,
                        status=ReleaseStatus.SCHEDULED,
                        scheduled_at=when,
                        zone=zone,
                    )
                )
            else:
                await self._change_release(
                    conn, row, ReleaseStatus.SCHEDULED, scheduled_at=when, zone=zone, rate_limits=0, error=None,
                    approved_version_id=version_id if connection_id is not None else None,
                )
            return ReleaseChange(await self._updated(conn, row), True)

    async def cancel(self, editor_id: int, draft_number: int, version_id: int, revision: int) -> ReleaseChange:
        async with self.engine.begin() as conn:
            row = await self._locked(conn, editor_id, draft_number)
            if problem := _guard(row, version_id, revision):
                return problem
            if row["status"] == ReleaseStatus.CANCELLED:
                return ReleaseChange(_card(row), False, "Выпуск уже отменён.")
            if row["status"] not in (ReleaseStatus.SCHEDULED, ReleaseStatus.FAILED):
                return ReleaseChange(_card(row), False, BLOCKED)
            await self._change_release(conn, row, ReleaseStatus.CANCELLED, error=None)
            return ReleaseChange(await self._updated(conn, row), True)

    async def retry(
        self, editor_id: int, draft_number: int, version_id: int, revision: int, now: datetime,
        *, channel_id: int | None = None,
    ) -> ReleaseChange:
        async with self.engine.begin() as conn:
            row = await self._locked(conn, editor_id, draft_number)
            if problem := _guard(row, version_id, revision):
                return problem
            if row["status"] != ReleaseStatus.FAILED:
                return ReleaseChange(_card(row), False, BLOCKED)
            if row["review_status"] != ReviewStatus.PASSED:
                return ReleaseChange(_card(row), False, "Перед повтором версия должна пройти проверку.")
            destination = await self._schedule_destination(conn, row, channel_id)
            if isinstance(destination, str):
                return ReleaseChange(_card(row), False, destination)
            _, connection_id = destination
            await self._change_release(
                conn, row, ReleaseStatus.SCHEDULED, rate_limits=0, error=None,
                approved_version_id=version_id if connection_id is not None else None,
            )
            return ReleaseChange(await self._updated(conn, row), True)

    async def claim_due(self, now: datetime) -> DeliveryAttempt | ReleaseCard | None:
        due = and_(
            self.destination,
            releases.c.status == ReleaseStatus.SCHEDULED,
            releases.c.scheduled_at <= now,
            or_(releases.c.retry_at.is_(None), releases.c.retry_at <= now),
        )
        candidate = (
            select(drafts.c.number, draft_requests.c.editor_id)
            .select_from(releases.join(drafts).join(draft_requests))
            .where(due)
            .order_by(releases.c.scheduled_at, releases.c.id)
            .limit(1)
        )
        if self.channel_id is not None:
            candidate = candidate.with_for_update(of=drafts, skip_locked=True)
        async with self.engine.begin() as conn:
            selected = (await conn.execute(candidate)).first()
            if selected is None:
                return None
            if self.channel_id is None:
                row = await self._locked(conn, selected.editor_id, selected.number)
            else:
                await self._lock_release(conn, selected.number)
                row = await self._row(conn, selected.editor_id, selected.number)
            if (
                row is None or row["status"] != ReleaseStatus.SCHEDULED
                or row["scheduled_at"] > now
                or (row["retry_at"] is not None and row["retry_at"] > now)
            ):
                return None
            if self.channel_id is None:
                destination = await self._schedule_destination(conn, row, row["channel_id"])
                if isinstance(destination, str):
                    await self._change_release(conn, row, ReleaseStatus.CANCELLED, retry_at=None, error=destination)
                    return await self._updated(conn, row)
                if row["approved_version_id"] != row["version_id"]:
                    await self._change_release(conn, row, ReleaseStatus.FAILED, error=APPROVAL_REQUIRED)
                    return await self._updated(conn, row)
            if row["review_status"] != ReviewStatus.PASSED:
                reason = row["review_error"] or "К сроку выпуска версия не прошла проверку по источникам."
                await self._change_release(conn, row, ReleaseStatus.FAILED, error=reason)
                return await self._updated(conn, row)
            attempt_id = await conn.scalar(
                insert(delivery_attempts)
                .values(
                    release_id=row["id"],
                    version_id=row["version_id"],
                    outcome="sending",
                    started_at=now,
                )
                .returning(delivery_attempts.c.id)
            )
            await self._change_release(conn, row, ReleaseStatus.SENDING, retry_at=None, error=None)
            return DeliveryAttempt(
                attempt_id, selected.editor_id, selected.number, row["version_id"], row["body"], row["channel_id"]
            )

    async def _attempt(self, conn, row):
        query = (
            select(delivery_attempts, draft_versions.c.body)
            .join(draft_versions, delivery_attempts.c.version_id == draft_versions.c.id)
            .where(delivery_attempts.c.release_id == row["id"])
            .order_by(delivery_attempts.c.id.desc())
            .limit(1)
        )
        return (await conn.execute(query)).mappings().one()

    async def _finish_attempt(self, conn, attempt, outcome, now, **values):
        await conn.execute(
            update(delivery_attempts)
            .where(delivery_attempts.c.id == attempt["id"])
            .values(outcome=outcome, finished_at=now, **values)
        )

    async def _publish(self, conn, row, attempt, receipt):
        # Ограничение уникальности защищает в том числе одновременную сверку двух выпусков.
        try:
            async with conn.begin_nested():
                await self._change_release(
                    conn,
                    row,
                    ReleaseStatus.PUBLISHED,
                    sent_version_id=attempt["version_id"],
                    message_id=receipt.message_id,
                    sent_at=receipt.sent_at,
                    error=None,
                )
        except IntegrityError as error:
            if (
                getattr(getattr(error.orig, "diag", None), "constraint_name", None)
                != "uq_releases_channel_message"
            ):
                raise
            return False
        return True

    async def finish_delivery(
        self, attempt: DeliveryAttempt, outcome: DeliveryOutcome, now: datetime
    ) -> ReleaseCard | None:
        async with self.engine.begin() as conn:
            row = await self._locked(conn, attempt.editor_id, attempt.draft_number)
            if row is None or row["status"] != ReleaseStatus.SENDING or attempt.channel_id != row["channel_id"]:
                return None
            captured = await self._attempt(conn, row)
            if (
                captured["id"] != attempt.id
                or captured["version_id"] != attempt.version_id
                or captured["outcome"] != "sending"
            ):
                return None
            kind = outcome.kind
            reason = outcome.reason
            if kind == DeliveryKind.SENT:
                if _valid_receipt(outcome.receipt, row["channel_id"]) and await self._publish(
                    conn, row, captured, outcome.receipt
                ):
                    await self._finish_attempt(conn, captured, kind, now)
                    return await self._updated(conn, row)
                kind = DeliveryKind.UNKNOWN
                reason = UNKNOWN_REASON
            if kind == DeliveryKind.RATE_LIMITED and outcome.retry_after is not None and outcome.retry_after >= 0:
                count = row["rate_limits"] + 1
                status = ReleaseStatus.SCHEDULED if count <= MAX_AUTOMATIC_RETRIES else ReleaseStatus.FAILED
                reason = reason or "Telegram ограничил частоту отправки."
                await self._change_release(
                    conn,
                    row,
                    status,
                    retry_at=now + timedelta(seconds=outcome.retry_after),
                    rate_limits=count,
                    error=reason,
                )
            elif kind == DeliveryKind.REJECTED:
                reason = reason or "Telegram отклонил отправку."
                await self._change_release(conn, row, ReleaseStatus.FAILED, error=reason)
            else:
                kind = DeliveryKind.UNKNOWN
                reason = reason or UNKNOWN_REASON
                await self._change_release(conn, row, ReleaseStatus.UNKNOWN, error=reason)
            await self._finish_attempt(conn, captured, kind, now, reason=reason, retry_after=outcome.retry_after)
            return await self._updated(conn, row)

    async def recover_sending(self) -> None:
        async with self.engine.begin() as conn:
            query = (
                select(drafts.c.number, draft_requests.c.editor_id)
                .select_from(releases.join(drafts).join(draft_requests))
                .where(self.destination, releases.c.status == ReleaseStatus.SENDING)
                .order_by(draft_requests.c.editor_id, drafts.c.number)
            )
            for number, editor_id in (await conn.execute(query)).all():
                row = await self._locked(conn, editor_id, number)
                if row["status"] == ReleaseStatus.SENDING:
                    attempt = await self._attempt(conn, row)
                    await self._finish_attempt(
                        conn, attempt, DeliveryKind.UNKNOWN, func.now(), reason=UNKNOWN_REASON
                    )
                    await self._change_release(conn, row, ReleaseStatus.UNKNOWN, error=UNKNOWN_REASON)

    async def reconcile(
        self, editor_id: int, draft_number: int, revision: int, receipt: DeliveryReceipt, text: str
    ) -> ReleaseChange:
        async with self.engine.begin() as conn:
            row = await self._locked(conn, editor_id, draft_number)
            if problem := _guard(row, revision=revision):
                return problem
            if row["status"] != ReleaseStatus.UNKNOWN:
                return ReleaseChange(_card(row), False, BLOCKED)
            attempt = await self._attempt(conn, row)
            # В пересланном сообщении Telegram указывает исходное время с точностью до секунды.
            if (
                attempt["outcome"] != DeliveryKind.UNKNOWN
                or text != attempt["body"]
                or not _valid_receipt(receipt, row["channel_id"])
                or receipt.sent_at < attempt["started_at"].replace(microsecond=0)
            ):
                return ReleaseChange(
                    _card(row), False, "Канал, текст или время сообщения не совпадают с попыткой."
                )
            if not await self._publish(conn, row, attempt, receipt):
                return ReleaseChange(_card(row), False, "Сообщение уже связано с другим выпуском.")
            await conn.execute(
                update(delivery_attempts)
                .where(delivery_attempts.c.id == attempt["id"])
                .values(outcome="reconciled", reconciled_at=func.now())
            )
            return ReleaseChange(await self._updated(conn, row), True)

    async def claim_review(self) -> ReviewTask | None:
        query = (
            select(drafts.c.number, draft_requests.c.editor_id)
            .select_from(drafts.join(draft_requests))
            .join(latest, true())
            .where(latest.c.review_status == ReviewStatus.PENDING)
            .order_by(latest.c.id)
            .limit(1)
            .with_for_update(of=drafts, skip_locked=True)
        )
        async with self.engine.begin() as conn:
            selected = (await conn.execute(query)).first()
            if selected is None:
                return None
            row = await self._row(conn, selected.editor_id, selected.number)
            if row["review_status"] != ReviewStatus.PENDING:
                return None
            await conn.execute(
                update(draft_versions)
                .where(draft_versions.c.id == row["version_id"])
                .values(review_status=ReviewStatus.CHECKING)
            )
            return ReviewTask(row["version_id"], _to_request(row, use_override=True), row["body"])

    async def finish_review(self, task: ReviewTask, result: ReviewResult) -> None:
        if result.status not in (ReviewStatus.PASSED, ReviewStatus.FAILED):
            raise ValueError("Нужен окончательный результат проверки.")
        async with self.engine.begin() as conn:
            await conn.execute(
                update(draft_versions)
                .where(
                    draft_versions.c.id == task.version_id,
                    draft_versions.c.review_status == ReviewStatus.CHECKING,
                )
                .values(
                    review_status=result.status,
                    review_report=result.report.model_dump(mode="json") if result.report else None,
                    review_error=result.reason,
                )
            )

    async def recover_reviews(self) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(
                update(draft_versions)
                .where(draft_versions.c.review_status == ReviewStatus.CHECKING)
                .values(review_status=ReviewStatus.PENDING)
            )
