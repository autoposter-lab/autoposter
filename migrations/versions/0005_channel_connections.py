"""Store editor-specific channel connections and approved versions."""

from alembic import op
import sqlalchemy as sa


revision = "0005_channel_connections"
down_revision = "0004_telegram_publication"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "channel_connections",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("editor_id", sa.BigInteger(), nullable=False),
        sa.Column("channel_id", sa.BigInteger(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.CheckConstraint("editor_id > 0 AND channel_id < 0", name="ck_channel_connections_ids"),
    )
    op.create_index(
        "uq_channel_connections_editor_active", "channel_connections", ["editor_id"],
        unique=True, postgresql_where=sa.text("active"),
    )
    op.create_index(
        "uq_channel_connections_channel_active", "channel_connections", ["channel_id"],
        unique=True, postgresql_where=sa.text("active"),
    )
    op.add_column(
        "releases", sa.Column("connection_id", sa.BigInteger(), sa.ForeignKey("channel_connections.id"))
    )
    op.add_column(
        "releases", sa.Column("approved_version_id", sa.BigInteger(), sa.ForeignKey("draft_versions.id"))
    )
    op.create_index(
        "uq_personal_release_draft", "releases", ["draft_number"],
        unique=True, postgresql_where=sa.text("connection_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.execute("LOCK TABLE channel_connections, releases IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM channel_connections) THEN
                RAISE EXCEPTION 'Cannot downgrade while personal channel connections exist';
            END IF;
        END
        $$
        """
    )
    op.drop_index("uq_personal_release_draft", table_name="releases")
    op.drop_column("releases", "approved_version_id")
    op.drop_column("releases", "connection_id")
    op.drop_table("channel_connections")
