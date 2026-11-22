"""Store source snapshots and verification rounds for grounded drafts."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


revision = "0002_grounded_drafts"
down_revision = "0001_draft_jobs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("draft_requests", sa.Column("materials", JSONB(none_as_null=True)))
    op.add_column("draft_attempts", sa.Column("grounding", JSONB(none_as_null=True)))


def downgrade() -> None:
    op.drop_column("draft_attempts", "grounding")
    op.drop_column("draft_requests", "materials")
