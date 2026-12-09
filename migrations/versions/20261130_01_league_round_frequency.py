"""Store the configured and historical league round frequencies.

Revision ID: 20261130_01
Revises: 20261126_01
"""

import sqlalchemy as sa
from alembic import op

revision = "20261130_01"
down_revision = "20261126_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("league", "league_round"):
        op.add_column(
            table,
            sa.Column(
                "round_frequency",
                sa.String(16),
                nullable=False,
                server_default="weekly",
                comment="Values: weekly, biweekly, monthly",
            ),
        )


def downgrade() -> None:
    op.drop_column("league_round", "round_frequency")
    op.drop_column("league", "round_frequency")
