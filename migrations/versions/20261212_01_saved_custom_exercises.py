"""Add per-user saved custom exercises.

Revision ID: 20261212_01
Revises: 20261205_01
"""

import sqlalchemy as sa
from alembic import op

revision = "20261212_01"
down_revision = "20261205_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "saved_custom_exercise",
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("exercise_id", sa.BigInteger(), sa.ForeignKey("exercise.id"), primary_key=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )


def downgrade() -> None:
    op.drop_table("saved_custom_exercise")
