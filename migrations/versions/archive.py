from alembic import op

revision = "archive"
down_revision = "queue"


def upgrade():
    op.execute("""
    CREATE EXTENSION IF NOT EXISTS vector;
    CREATE TABLE posts (
        id bigserial PRIMARY KEY, owner bigint NOT NULL REFERENCES users ON DELETE CASCADE,
        channel bigint NOT NULL, message_id bigint NOT NULL, published timestamptz NOT NULL,
        edited timestamptz NOT NULL, event bigint, body text NOT NULL, links jsonb NOT NULL,
        media boolean NOT NULL, version int NOT NULL DEFAULT 1, UNIQUE(owner,channel,message_id)
    );
    CREATE TABLE vectors (
        post bigint REFERENCES posts ON DELETE CASCADE, version int NOT NULL,
        part int, embedding vector(1536) NOT NULL, PRIMARY KEY(post,part)
    );
    CREATE TABLE imports (
        id bigserial PRIMARY KEY, owner bigint NOT NULL REFERENCES users ON DELETE CASCADE,
        payload jsonb, saved int, skipped int NOT NULL DEFAULT 0, error text,
        state text NOT NULL DEFAULT 'queued', attempt int NOT NULL DEFAULT 0
    );
    CREATE TABLE materials (
        id bigserial PRIMARY KEY, dialog bigint NOT NULL REFERENCES dialogs ON DELETE CASCADE,
        name text NOT NULL, mime text NOT NULL, object_key text
    );
    CREATE TABLE expenses (
        id bigserial PRIMARY KEY, owner bigint REFERENCES users ON DELETE SET NULL,
        model text, kind text, started timestamptz DEFAULT now(), duration float,
        input_tokens bigint, output_tokens bigint, cost numeric, failed boolean
    );
    """)


def downgrade():
    op.execute("DROP TABLE expenses, materials, imports, vectors, posts")
