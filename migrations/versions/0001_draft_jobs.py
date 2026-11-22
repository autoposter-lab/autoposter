"""Create draft requests, generation attempts and draft versions."""

from alembic import op
import sqlalchemy as sa


revision = "0001_draft_jobs"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "draft_requests",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("editor_id", sa.BigInteger(), nullable=False),
        sa.Column("topic", sa.Text(), nullable=False),
        sa.Column("audience", sa.Text(), nullable=False),
        sa.Column("language", sa.Text(), nullable=False),
        sa.Column("min_chars", sa.Integer(), nullable=False),
        sa.Column("max_chars", sa.Integer(), nullable=False),
        sa.Column("current_attempt", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "min_chars >= 1 AND min_chars <= max_chars AND max_chars <= 4096",
            name="ck_draft_requests_length",
        ),
    )
    op.create_index("ix_draft_requests_editor_created", "draft_requests", ["editor_id", "created_at", "id"])
    op.create_table(
        "draft_attempts",
        sa.Column("request_id", sa.Uuid(), sa.ForeignKey("draft_requests.id"), primary_key=True),
        sa.Column("attempt", sa.Integer(), primary_key=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("error", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("attempt >= 1", name="ck_draft_attempts_number"),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'ready', 'failed', 'interrupted')",
            name="ck_draft_attempts_status",
        ),
    )
    op.create_index("ix_draft_attempts_status_created", "draft_attempts", ["status", "created_at", "request_id"])
    op.create_foreign_key(
        "fk_draft_requests_current_attempt",
        "draft_requests",
        "draft_attempts",
        ["id", "current_attempt"],
        ["request_id", "attempt"],
        deferrable=True,
        initially="DEFERRED",
    )
    op.create_table(
        "drafts",
        sa.Column("number", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("request_id", sa.Uuid(), sa.ForeignKey("draft_requests.id"), nullable=False),
        sa.UniqueConstraint("request_id", name="uq_drafts_request_id"),
    )
    op.create_table(
        "draft_versions",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("request_id", sa.Uuid(), sa.ForeignKey("drafts.request_id"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(["request_id", "attempt"], ["draft_attempts.request_id", "draft_attempts.attempt"]),
        sa.UniqueConstraint("request_id", "version", name="uq_draft_versions_request_version"),
        sa.CheckConstraint("version >= 1", name="ck_draft_versions_number"),
    )


def downgrade() -> None:
    op.drop_table("draft_versions")
    op.drop_table("drafts")
    op.drop_constraint("fk_draft_requests_current_attempt", "draft_requests", type_="foreignkey")
    op.drop_table("draft_attempts")
    op.drop_table("draft_requests")
