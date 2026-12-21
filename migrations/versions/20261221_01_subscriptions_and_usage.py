"""Add user_subscriptions and form_check_usage_events tables.

Revision ID: 20261221_01
Revises: 20261216_01
"""

import sqlalchemy as sa
from alembic import op

revision = "20261221_01"
down_revision = "20261216_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "user_subscriptions",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "plan",
            sa.String(length=16),
            server_default="free",
            nullable=False,
            comment="Values: free, premium",
        ),
        sa.Column("premium_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("premium_period_ends_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "cancel_at_period_end",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column("free_period_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "free_form_checks_used",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "free_agent_answers_used",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "tour_status",
            sa.String(length=16),
            server_default="pending",
            nullable=False,
            comment="Values: pending, completed, dismissed",
        ),
        sa.Column("tour_updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_user_subscriptions_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_user_subscriptions")),
    )

    op.create_table(
        "form_check_usage_events",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("attempt_id", sa.String(length=64), nullable=False),
        sa.Column("counted", sa.Boolean(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_form_check_usage_events_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_form_check_usage_events")),
        sa.UniqueConstraint(
            "user_id",
            "attempt_id",
            name=op.f("uq_form_check_usage_events_user_id"),
        ),
    )
    op.create_index(
        op.f("ix_form_check_usage_events_user_id"),
        "form_check_usage_events",
        ["user_id"],
    )


def downgrade() -> None:
    op.drop_index(
        op.f("ix_form_check_usage_events_user_id"),
        table_name="form_check_usage_events",
    )
    op.drop_table("form_check_usage_events")
    op.drop_table("user_subscriptions")
