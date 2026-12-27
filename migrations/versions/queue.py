from alembic import op
from procrastinate.schema import SchemaManager

revision = "queue"
down_revision = "mvp"


def upgrade():
    op.get_bind().exec_driver_sql(SchemaManager.get_schema().replace("%", "%%"))


def downgrade():
    raise RuntimeError("Удаление общей очереди не поддерживается.")
