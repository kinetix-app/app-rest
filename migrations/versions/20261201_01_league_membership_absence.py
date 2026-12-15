"""Track league departures and invitation-based returns.

Revision ID: 20261201_01
Revises: 20261130_03
"""

import sqlalchemy as sa
from alembic import op

revision = "20261201_01"
down_revision = "20261130_03"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "league_membership_absence",
        sa.Column("league_id", sa.BigInteger, primary_key=True),
        sa.Column("user_id", sa.BigInteger, primary_key=True),
        sa.Column("left_at", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("rejoined_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["user_id", "league_id"], ["league_member.user_id", "league_member.league_id"]
        ),
        sa.CheckConstraint("rejoined_at >= left_at", name="chronological"),
    )
    op.create_index(
        "uq_league_membership_absence_open",
        "league_membership_absence",
        ["league_id", "user_id"],
        unique=True,
        postgresql_where=sa.text("rejoined_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_table("league_membership_absence")
