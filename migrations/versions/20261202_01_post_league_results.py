"""Link posts to leagues and saved league round results.

Revision ID: 20261202_01
Revises: 20261201_01
"""

import sqlalchemy as sa
from alembic import op

revision = "20261202_01"
down_revision = "20261201_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "post",
        "type",
        existing_type=sa.String(14),
        existing_nullable=False,
        comment="Values: SESSION, LEAGUE_PENALTY, LEAGUE_RESULT, GENERAL",
    )
    op.add_column(
        "post",
        sa.Column(
            "league_id",
            sa.BigInteger(),
            nullable=True,
            comment="Target league for LEAGUE visibility or shared league results",
        ),
    )
    op.add_column(
        "post",
        sa.Column(
            "league_result_id",
            sa.BigInteger(),
            nullable=True,
            comment="Shared saved round result; at most one post per user and result",
        ),
    )
    op.create_foreign_key(
        op.f("fk_post_league_id_league"),
        "post",
        "league",
        ["league_id"],
        ["id"],
    )
    op.create_foreign_key(
        op.f("fk_post_league_id_league_result"),
        "post",
        "league_result",
        ["league_id", "league_result_id"],
        ["league_id", "id"],
    )
    op.create_unique_constraint(
        "uq_post_user_id_league_result_id",
        "post",
        ["user_id", "league_result_id"],
    )
    op.create_index(op.f("ix_post_league_id"), "post", ["league_id"])


def downgrade() -> None:
    op.drop_index(op.f("ix_post_league_id"), table_name="post")
    op.drop_constraint("uq_post_user_id_league_result_id", "post", type_="unique")
    op.drop_constraint(op.f("fk_post_league_id_league_result"), "post", type_="foreignkey")
    op.drop_constraint(op.f("fk_post_league_id_league"), "post", type_="foreignkey")
    op.drop_column("post", "league_result_id")
    op.drop_column("post", "league_id")
    op.alter_column(
        "post",
        "type",
        existing_type=sa.String(14),
        existing_nullable=False,
        comment="Values: SESSION, LEAGUE_PENALTY, GENERAL",
    )
