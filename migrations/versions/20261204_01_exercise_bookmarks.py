"""Add per-user exercise bookmarks.

Revision ID: 20261204_01
Revises: 20261202_01
"""

import sqlalchemy as sa
from alembic import op

revision = "20261204_01"
down_revision = "20261202_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "exercise_bookmark",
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
    op.drop_table("exercise_bookmark")
