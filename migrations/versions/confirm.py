from alembic import op

revision = "confirm"
down_revision = "archive"


def upgrade():
    op.execute("ALTER TABLE dialogs ADD COLUMN delete_token text")


def downgrade():
    op.execute("ALTER TABLE dialogs DROP COLUMN delete_token")
