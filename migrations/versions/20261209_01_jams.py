"""Add Jams: shared workouts friends join through a link, and Jam posts.

Revision ID: 20261209_01
Revises: 20261204_01
"""

import sqlalchemy as sa
from alembic import op

revision = "20261209_01"
down_revision = "20261204_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "jam",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("creator_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "routine_id",
            sa.BigInteger(),
            nullable=False,
            comment="Creator's routine every participant performs",
        ),
        sa.Column("title", sa.String(150), nullable=False, comment="Routine name when created"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "expires_at",
            sa.DateTime(timezone=True),
            nullable=False,
            comment="Links and joining stop at this instant (24 hours after creation)",
        ),
        sa.Column(
            "ended_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="Set when the creator ends the Jam before it expires",
        ),
        sa.ForeignKeyConstraint(["creator_id"], ["users.id"], name=op.f("fk_jam_creator_id_users")),
        sa.ForeignKeyConstraint(
            ["routine_id"], ["routine.id"], name=op.f("fk_jam_routine_id_routine")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_jam")),
    )
    op.create_index(op.f("ix_jam_creator_id"), "jam", ["creator_id"])
    op.create_table(
        "jam_participant",
        sa.Column("jam_id", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "joined_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "training_session_id",
            sa.BigInteger(),
            nullable=True,
            comment="The participant's own completed workout for this Jam",
        ),
        sa.ForeignKeyConstraint(["jam_id"], ["jam.id"], name=op.f("fk_jam_participant_jam_id_jam")),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_jam_participant_user_id_users")
        ),
        sa.ForeignKeyConstraint(
            ["training_session_id"],
            ["training_session.id"],
            name=op.f("fk_jam_participant_training_session_id_training_session"),
        ),
        sa.PrimaryKeyConstraint("jam_id", "user_id", name=op.f("pk_jam_participant")),
        sa.UniqueConstraint(
            "training_session_id", name=op.f("uq_jam_participant_training_session_id")
        ),
    )
    op.create_index(op.f("ix_jam_participant_user_id"), "jam_participant", ["user_id"])
    op.create_table(
        "jam_link",
        sa.Column("token_hash", sa.String(64), nullable=False, comment="SHA-256 of the link token"),
        sa.Column("jam_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["jam_id"], ["jam.id"], name=op.f("fk_jam_link_jam_id_jam")),
        sa.PrimaryKeyConstraint("token_hash", name=op.f("pk_jam_link")),
    )
    op.create_index(op.f("ix_jam_link_jam_id"), "jam_link", ["jam_id"])
    op.add_column(
        "post",
        sa.Column(
            "jam_id",
            sa.BigInteger(),
            nullable=True,
            comment=(
                "Jam the shared workout was done in, shown on the post when the author chose to"
            ),
        ),
    )
    op.create_foreign_key(op.f("fk_post_jam_id_jam"), "post", "jam", ["jam_id"], ["id"])


def downgrade() -> None:
    op.drop_constraint(op.f("fk_post_jam_id_jam"), "post", type_="foreignkey")
    op.drop_column("post", "jam_id")
    op.drop_index(op.f("ix_jam_link_jam_id"), table_name="jam_link")
    op.drop_table("jam_link")
    op.drop_index(op.f("ix_jam_participant_user_id"), table_name="jam_participant")
    op.drop_table("jam_participant")
    op.drop_index(op.f("ix_jam_creator_id"), table_name="jam")
    op.drop_table("jam")
