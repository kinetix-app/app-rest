"""Persist in-app notifications independently of push."""

import sqlalchemy as sa
from alembic import op

revision = "20261212_01"
down_revision = "20261209_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "in_app_notification",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "user_id",
            sa.BigInteger(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("actor_id", sa.BigInteger(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("target_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("read_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_in_app_notification_user_id", "in_app_notification", ["user_id"])


def downgrade() -> None:
    op.drop_table("in_app_notification")
