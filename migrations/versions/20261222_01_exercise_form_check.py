"""Flag the catalogue exercises that AI form check can analyse.

Revision ID: 20261222_01
Revises: 20261221_04
"""

import sqlalchemy as sa
from alembic import op

revision = "20261222_01"
down_revision = "20261221_04"
branch_labels = None
depends_on = None

# Frozen copy of app.features.training.form_check.FORM_CHECK_EXERCISE_NAMES at this revision.
_NAMES = (
    "arnold press",
    "back squat",
    "barbell back squat",
    "barbell hip thrust",
    "barbell squat",
    "bench dip",
    "biceps curl",
    "chair dip",
    "close grip push up",
    "cross body hammer curl",
    "crunch",
    "crunch floor",
    "crunches",
    "decline push up",
    "diamond push up",
    "dip on floor with chair",
    "dumbbell arnold press",
    "dumbbell curl",
    "dumbbell front raise",
    "dumbbell goblet squat",
    "dumbbell hammer curl",
    "dumbbell lateral raise",
    "dumbbell one arm bent over row",
    "dumbbell row",
    "dumbbell shoulder press",
    "elevanted push up",
    "elevated push up",
    "floor crunch",
    "front raise",
    "goblet squat",
    "hammer curl",
    "hip thrust",
    "hip thrusts",
    "incline push up",
    "lateral raise",
    "military press",
    "one arm bent over row",
    "one arm dumbbell row",
    "push up",
    "pushup",
    "seated shoulder press",
    "shoulder press",
    "side lateral raise",
    "squat",
    "sumo squat",
    "tricep dip",
    "triceps dip",
    "triceps dips",
    "wide grip push up",
    "wide hand push up",
    "wide push up",
)


def upgrade() -> None:
    op.add_column(
        "exercise",
        sa.Column(
            "form_check",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
            comment=(
                "True when the application's AI form check can analyse this catalogue "
                "exercise. Custom exercises are always false."
            ),
        ),
    )
    # Same normalization as the seed: lowercase, every other run of characters is one space.
    op.execute(
        sa.text(
            "UPDATE exercise SET form_check = true "
            "WHERE user_id IS NULL "
            "AND trim(regexp_replace(lower(name), '[^a-z0-9]+', ' ', 'g')) = ANY(:names)"
        ).bindparams(sa.bindparam("names", value=list(_NAMES), type_=sa.ARRAY(sa.Text())))
    )


def downgrade() -> None:
    op.drop_column("exercise", "form_check")
