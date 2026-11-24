"""Store blog series plans and the inputs used by each generation attempt."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


revision = "0003_blog_series"
down_revision = "0002_grounded_drafts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "blog_series",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("editor_id", sa.BigInteger(), nullable=False),
        sa.Column("profile", JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_blog_series_editor_created", "blog_series", ["editor_id", "created_at", "id"])
    op.create_table(
        "series_posts",
        sa.Column("series_id", sa.Uuid(), sa.ForeignKey("blog_series.id"), primary_key=True),
        sa.Column("number", sa.Integer(), primary_key=True),
        sa.Column("angle", sa.Text(), nullable=False),
        sa.Column("contribution", sa.Text(), nullable=False),
        sa.Column("request_id", sa.Uuid(), sa.ForeignKey("draft_requests.id"), nullable=False),
        sa.Column("accepted_version_id", sa.BigInteger(), sa.ForeignKey("draft_versions.id")),
        sa.UniqueConstraint("request_id", name="uq_series_posts_request_id"),
        sa.CheckConstraint("number BETWEEN 1 AND 10", name="ck_series_posts_number"),
    )
    op.add_column("draft_attempts", sa.Column("materials_override", JSONB(none_as_null=True)))
    op.add_column("draft_attempts", sa.Column("series_history_version_ids", JSONB(none_as_null=True)))


def downgrade() -> None:
    # Keep concurrent submissions out until the check and schema changes commit.
    op.execute("LOCK TABLE blog_series IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM blog_series) THEN
                RAISE EXCEPTION
                    'Cannot downgrade while blog series exist: earlier versions cannot preserve post order, version links or updated materials';
            END IF;
        END
        $$
        """
    )
    op.drop_column("draft_attempts", "series_history_version_ids")
    op.drop_column("draft_attempts", "materials_override")
    op.drop_table("series_posts")
    op.drop_table("blog_series")
