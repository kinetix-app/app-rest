"""Store round scoring rules and credit multiple workouts per day.

Revision ID: 20261130_02
Revises: 20261130_01
"""

import sqlalchemy as sa
from alembic import op

revision = "20261130_02"
down_revision = "20261130_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("league", "league_round"):
        op.add_column(
            table,
            sa.Column(
                "scoring_formula",
                sa.String(32),
                nullable=False,
                server_default="gym_volume",
                comment="Values: gym_volume, workout_count, training_minutes",
            ),
        )
        op.add_column(
            table,
            sa.Column(
                "minimum_workout_minutes",
                sa.SmallInteger(),
                nullable=False,
                server_default=sa.text("0"),
                comment="Values: 0, 10, 20, 30; 0 means no minimum",
            ),
        )
        op.add_column(
            table,
            sa.Column(
                "daily_workout_limit",
                sa.SmallInteger(),
                nullable=True,
                server_default=sa.text("1"),
                comment="Values: 1, 2, 3, NULL; NULL means unlimited",
            ),
        )
    op.drop_constraint("pk_league_score", "league_score", type_="primary")
    op.create_primary_key("pk_league_score", "league_score", ["league_id", "session_id"])
    op.create_index(
        "ix_league_score_member_day",
        "league_score",
        ["league_id", "user_id", "local_day", "session_id"],
    )
    op.alter_column("league_score", "volume_kg_reps", nullable=True)
    op.alter_column("league_score", "body_weight_kg", nullable=True)


def downgrade() -> None:
    # Older revisions cannot represent any of the new rules or their saved results.
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM league
                WHERE scoring_formula <> 'gym_volume' OR minimum_workout_minutes <> 0
                    OR daily_workout_limit IS DISTINCT FROM 1
                UNION ALL
                SELECT 1 FROM league_round
                WHERE scoring_formula <> 'gym_volume' OR minimum_workout_minutes <> 0
                    OR daily_workout_limit IS DISTINCT FROM 1
            ) THEN
                RAISE EXCEPTION 'Cannot downgrade configured league scoring rules';
            END IF;
        END
        $$;
        """
    )
    op.alter_column("league_score", "body_weight_kg", nullable=False)
    op.alter_column("league_score", "volume_kg_reps", nullable=False)
    op.drop_index("ix_league_score_member_day", table_name="league_score")
    op.drop_constraint("pk_league_score", "league_score", type_="primary")
    op.create_primary_key("pk_league_score", "league_score", ["league_id", "user_id", "local_day"])
    for table in ("league_round", "league"):
        op.drop_column(table, "daily_workout_limit")
        op.drop_column(table, "minimum_workout_minutes")
        op.drop_column(table, "scoring_formula")
