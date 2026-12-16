"""Add direct friend invitations for leagues and Jams.

Revision ID: 20261216_02
Revises: 20261216_01
"""

import sqlalchemy as sa
from alembic import op

revision = "20261216_02"
down_revision = "20261216_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "league_direct_invitation",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "league_id",
            sa.BigInteger(),
            sa.ForeignKey("league.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "inviter_id",
            sa.BigInteger(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "recipient_id",
            sa.BigInteger(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.String(16),
            nullable=False,
            comment="Values: pending, accepted, declined",
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("responded_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_league_direct_invitation_recipient_id",
        "league_direct_invitation",
        ["recipient_id"],
    )
    op.create_index(
        "uq_league_direct_invitation_open",
        "league_direct_invitation",
        ["league_id", "recipient_id"],
        unique=True,
        postgresql_where=sa.text("responded_at IS NULL"),
    )

    op.create_table(
        "jam_direct_invitation",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "jam_id",
            sa.BigInteger(),
            sa.ForeignKey("jam.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "inviter_id",
            sa.BigInteger(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "recipient_id",
            sa.BigInteger(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.String(16),
            nullable=False,
            comment="Values: pending, accepted, declined",
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("responded_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_jam_direct_invitation_recipient_id",
        "jam_direct_invitation",
        ["recipient_id"],
    )
    op.create_index(
        "uq_jam_direct_invitation_open",
        "jam_direct_invitation",
        ["jam_id", "recipient_id"],
        unique=True,
        postgresql_where=sa.text("responded_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_table("jam_direct_invitation")
    op.drop_table("league_direct_invitation")
