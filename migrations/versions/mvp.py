from alembic import op

revision = "mvp"
down_revision = None


def upgrade():
    op.execute("""
    CREATE TABLE users (
        id bigint PRIMARY KEY, active boolean NOT NULL DEFAULT true,
        started boolean NOT NULL DEFAULT false, valid_after bigint NOT NULL DEFAULT 0,
        action text, request integer, target bigint,
        channel bigint, name text, connected timestamptz, cleared timestamptz
    );
    CREATE TABLE updates (id bigint PRIMARY KEY);
    CREATE TABLE dialogs (
        id bigserial PRIMARY KEY, owner bigint NOT NULL REFERENCES users ON DELETE CASCADE,
        thread bigint NOT NULL, title text, request_id uuid,
        waiting text, card bigint, receipt bigint,
        document jsonb, attachment_id bigint, version int NOT NULL DEFAULT 0,
        manual boolean NOT NULL DEFAULT false, published int,
        preview text, chosen timestamptz, channel_request integer, return_version int,
        UNIQUE(owner, thread), UNIQUE(owner, request_id)
    );
    CREATE TABLE jobs (
        id bigserial PRIMARY KEY, dialog bigint NOT NULL REFERENCES dialogs ON DELETE CASCADE,
        prompt text NOT NULL, answer text, state text NOT NULL DEFAULT 'queued',
        attempt int NOT NULL DEFAULT 0, version int, cutoff bigint NOT NULL DEFAULT 0
    );
    CREATE TABLE releases (
        id bigserial PRIMARY KEY, dialog bigint NOT NULL REFERENCES dialogs ON DELETE CASCADE,
        channel bigint NOT NULL, version int NOT NULL, document jsonb NOT NULL,
        attachment_id bigint, due timestamptz, state text NOT NULL DEFAULT 'pending',
        message_id bigint, attempt int NOT NULL DEFAULT 0
    );
    CREATE UNIQUE INDEX current_release ON releases(dialog) WHERE state IN ('pending','sending');
    """)


def downgrade():
    op.execute("DROP TABLE releases, jobs, dialogs, updates, users")
