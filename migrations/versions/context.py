from alembic import op

revision = "context"
down_revision = "confirm"


def upgrade():
    op.execute("""
    CREATE TABLE dialog_contexts (
        dialog bigint PRIMARY KEY REFERENCES dialogs ON DELETE CASCADE,
        model text NOT NULL, version int NOT NULL, messages bytea NOT NULL
    );
    ALTER TABLE expenses ADD COLUMN cache_read_tokens bigint,
        ADD COLUMN cache_write_tokens bigint;
    """)


def downgrade():
    op.execute("""
    ALTER TABLE expenses DROP COLUMN cache_read_tokens, DROP COLUMN cache_write_tokens;
    DROP TABLE dialog_contexts;
    """)
