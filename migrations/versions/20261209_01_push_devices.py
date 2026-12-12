"""Add push notification device registrations per account installation.

Revision ID: 20261209_01
Revises: 20261126_01
"""

import sqlalchemy as sa
from alembic import op

revision = "20261209_01"
down_revision = "20261126_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "push_device",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("installation_id", sa.String(length=64), nullable=False),
        sa.Column("platform", sa.String(length=16), nullable=False, comment="Values: android, ios"),
        sa.Column(
            "provider",
            sa.String(length=16),
            nullable=False,
            comment="Values: fcm, expo, apns",
        ),
        sa.Column("push_token", sa.String(length=4096), nullable=False),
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
            name=op.f("fk_push_device_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_push_device")),
        sa.UniqueConstraint("push_token", name=op.f("uq_push_device_push_token")),
        sa.UniqueConstraint(
            "user_id", "installation_id", name=op.f("uq_push_device_user_id_installation_id")
        ),
    )
    op.create_index(op.f("ix_push_device_user_id"), "push_device", ["user_id"])


def downgrade() -> None:
    op.drop_index(op.f("ix_push_device_user_id"), table_name="push_device")
    op.drop_table("push_device")
