"""Track imported Actions history and designate portal operators."""

import sqlalchemy as sa
from alembic import op

revision = "90c4d2a7e631"
down_revision = "5f0b2f6d9a31"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "users",
        sa.Column(
            "is_operator", sa.Boolean(), server_default=sa.false(), nullable=False
        ),
    )
    op.add_column(
        "pipelines",
        sa.Column(
            "launch_enabled", sa.Boolean(), server_default=sa.true(), nullable=False
        ),
    )
    op.add_column("runs", sa.Column("source_event", sa.String(64)))
    op.add_column("runs", sa.Column("external_updated_at", sa.DateTime(timezone=True)))
    op.alter_column("runs", "user_id", nullable=True)


def downgrade():
    op.execute(
        "UPDATE chats SET run_id = NULL "
        "WHERE run_id IN (SELECT id FROM runs WHERE user_id IS NULL)"
    )
    for table in ("artifacts", "jobs"):
        op.execute(
            f"DELETE FROM {table} "
            "WHERE run_id IN (SELECT id FROM runs WHERE user_id IS NULL)"
        )
    op.execute("DELETE FROM runs WHERE user_id IS NULL")
    op.alter_column("runs", "user_id", nullable=False)
    op.drop_column("runs", "external_updated_at")
    op.drop_column("runs", "source_event")
    op.drop_column("pipelines", "launch_enabled")
    op.drop_column("users", "is_operator")
