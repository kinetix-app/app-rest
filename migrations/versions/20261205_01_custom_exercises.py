"""Add private picture storage and soft delete support for custom exercises.

Revision ID: 20261205_01
Revises: 20261204_01
"""

import sqlalchemy as sa
from alembic import op

revision = "20261205_01"
down_revision = "20261204_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("exercise", sa.Column("picture_blob_name", sa.Text(), nullable=True))
    op.add_column(
        "exercise",
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("exercise", "deleted_at")
    op.drop_column("exercise", "picture_blob_name")
