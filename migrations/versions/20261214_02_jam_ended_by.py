"""Record who ended a Jam: any participant can end it for everyone (Kinetix-043).

Revision ID: 20261214_02
Revises: 20261214_01
"""

import sqlalchemy as sa
from alembic import op

revision = "20261214_02"
down_revision = "20261214_01"
branch_labels = None
depends_on = None

ENDED_AT_BEFORE = "Set when the creator ends the Jam before it expires"
ENDED_AT_AFTER = "Set when a participant ends the Jam for everyone before it expires"


def upgrade() -> None:
    op.add_column(
        "jam",
        sa.Column(
            "ended_by",
            sa.BigInteger(),
            nullable=True,
            comment="Participant who ended the Jam for everyone; null while open or if it expired",
        ),
    )
    op.create_foreign_key(op.f("fk_jam_ended_by_users"), "jam", "users", ["ended_by"], ["id"])
    op.alter_column(
        "jam",
        "ended_at",
        existing_type=sa.DateTime(timezone=True),
        existing_nullable=True,
        comment=ENDED_AT_AFTER,
        existing_comment=ENDED_AT_BEFORE,
    )
    # Jams ended before this revision could only be ended by their creator.
    op.execute("UPDATE jam SET ended_by = creator_id WHERE ended_at IS NOT NULL")


def downgrade() -> None:
    op.alter_column(
        "jam",
        "ended_at",
        existing_type=sa.DateTime(timezone=True),
        existing_nullable=True,
        comment=ENDED_AT_BEFORE,
        existing_comment=ENDED_AT_AFTER,
    )
    op.drop_constraint(op.f("fk_jam_ended_by_users"), "jam", type_="foreignkey")
    op.drop_column("jam", "ended_by")
