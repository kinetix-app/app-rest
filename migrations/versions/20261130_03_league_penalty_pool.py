"""Store league penalty pools by effective round boundary.

Revision ID: 20261130_03
Revises: 20261130_02
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "20261130_03"
down_revision = "20261130_02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "league_penalty_pool",
        sa.Column("league_id", sa.BigInteger, sa.ForeignKey("league.id"), primary_key=True),
        sa.Column("effective_at", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("penalties", ARRAY(sa.Text), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("league_penalty_pool")
