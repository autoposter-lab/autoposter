"""Store editorial revisions, Telegram schedules and individual delivery attempts."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


revision = "0004_telegram_publication"
down_revision = "0003_blog_series"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("draft_versions", sa.Column("editor_id", sa.BigInteger()))
    op.add_column("draft_versions", sa.Column("edited_at", sa.DateTime(timezone=True)))
    op.add_column(
        "draft_versions", sa.Column("previous_version_id", sa.BigInteger(), sa.ForeignKey("draft_versions.id"))
    )
    op.add_column("draft_versions", sa.Column("review_status", sa.Text(), nullable=False, server_default="passed"))
    op.add_column("draft_versions", sa.Column("review_report", JSONB(none_as_null=True)))
    op.add_column("draft_versions", sa.Column("review_error", sa.Text()))
    op.create_check_constraint(
        "ck_draft_versions_review", "draft_versions", "review_status IN ('pending','checking','passed','failed')"
    )
    op.create_table(
        "releases",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("draft_number", sa.BigInteger(), sa.ForeignKey("drafts.number"), nullable=False),
        sa.Column("platform", sa.Text(), nullable=False),
        sa.Column("channel_id", sa.BigInteger(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("scheduled_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("zone", sa.Text(), nullable=False),
        sa.Column("retry_at", sa.DateTime(timezone=True)),
        sa.Column("rate_limits", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error", sa.Text()),
        sa.Column("sent_version_id", sa.BigInteger(), sa.ForeignKey("draft_versions.id")),
        sa.Column("message_id", sa.BigInteger()),
        sa.Column("sent_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("draft_number", "platform", "channel_id", name="uq_releases_destination"),
        sa.UniqueConstraint("channel_id", "message_id", name="uq_releases_channel_message"),
        sa.CheckConstraint(
            "status IN ('scheduled','sending','published','cancelled','failed','unknown')",
            name="ck_releases_status",
        ),
    )
    op.create_index("ix_releases_due", "releases", ["platform", "channel_id", "status", "scheduled_at"])
    op.create_table(
        "delivery_attempts",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("release_id", sa.BigInteger(), sa.ForeignKey("releases.id"), nullable=False),
        sa.Column("version_id", sa.BigInteger(), sa.ForeignKey("draft_versions.id"), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("reconciled_at", sa.DateTime(timezone=True)),
        sa.Column("outcome", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text()),
        sa.Column("retry_after", sa.BigInteger()),
        sa.CheckConstraint(
            "outcome IN ('sending','sent','rate_limited','rejected','unknown','reconciled')",
            name="ck_delivery_attempts_outcome",
        ),
    )
    op.create_index("ix_delivery_attempts_release", "delivery_attempts", ["release_id", "id"])


def downgrade() -> None:
    op.execute("LOCK TABLE drafts, draft_versions, releases, delivery_attempts IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM releases) OR EXISTS (SELECT 1 FROM draft_versions WHERE source = 'editor') THEN
                RAISE EXCEPTION 'Cannot downgrade while releases or editorial versions exist';
            END IF;
        END
        $$
    """
    )
    op.drop_table("delivery_attempts")
    op.drop_table("releases")
    op.drop_constraint("ck_draft_versions_review", "draft_versions", type_="check")
    for column in (
        "review_error",
        "review_report",
        "review_status",
        "previous_version_id",
        "edited_at",
        "editor_id",
    ):
        op.drop_column("draft_versions", column)
