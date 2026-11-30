from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.features.leagues.scoring_rules import (
    MICROSECONDS_PER_MINUTE,
    ScoringFormula,
    ScoringRules,
    score_workout,
)


@pytest.mark.parametrize(
    ("formula", "expected"),
    [
        (ScoringFormula.GYM_VOLUME, 10),
        (ScoringFormula.WORKOUT_COUNT, 1),
        (ScoringFormula.TRAINING_MINUTES, 30),
    ],
)
def test_same_workout_uses_round_formula(formula, expected):
    assert (
        score_workout(
            ScoringRules(formula=formula),
            activity_type="gym",
            duration_us=30 * MICROSECONDS_PER_MINUTE + 45_000_000,
            volume_kg_reps=Decimal(1600),
            body_weight_kg=Decimal(80),
        )
        == expected
    )


def test_minimum_is_inclusive_and_count_does_not_require_weight_or_volume():
    rules = ScoringRules(formula=ScoringFormula.WORKOUT_COUNT, minimum_workout_minutes=10)
    details = {"volume_kg_reps": Decimal(0), "body_weight_kg": None}
    minimum = 10 * MICROSECONDS_PER_MINUTE
    assert score_workout(rules, activity_type="gym", duration_us=minimum, **details) == 1
    assert score_workout(rules, activity_type="gym", duration_us=minimum - 1, **details) is None
    assert score_workout(rules, activity_type="running", duration_us=minimum, **details) is None


def test_unsupported_rule_values_are_rejected():
    with pytest.raises(ValidationError):
        ScoringRules.model_validate({"formula": "custom", "minimum_workout_minutes": 17})
    with pytest.raises(ValidationError):
        ScoringRules.model_validate({"daily_workout_limit": 0})
    with pytest.raises(ValidationError):
        ScoringRules.model_validate({"daily_workout_limit": True})
