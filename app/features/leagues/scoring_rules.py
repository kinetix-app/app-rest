"""Named competition formulas and their per-round rule snapshots."""

from collections.abc import Mapping
from decimal import Decimal
from enum import StrEnum
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, field_validator

from app.features.leagues.calculation import FORMULA_VERSION, calculate_score

MICROSECONDS_PER_MINUTE = 60_000_000


class ScoringFormula(StrEnum):
    GYM_VOLUME = "gym_volume"
    WORKOUT_COUNT = "workout_count"
    TRAINING_MINUTES = "training_minutes"


class ScoringRules(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    formula: ScoringFormula = ScoringFormula.GYM_VOLUME
    minimum_workout_minutes: Literal[0, 10, 20, 30] = 0
    daily_workout_limit: Literal[1, 2, 3] | None = 1

    @field_validator("minimum_workout_minutes", "daily_workout_limit", mode="before")
    @classmethod
    def integer_choice(cls, value: object) -> object:
        if value is not None and type(value) is not int:
            raise ValueError("Choose one of the supported integers")
        return value

    @classmethod
    def from_columns(cls, row: Mapping[str, object]) -> Self:
        return cls.model_validate(
            {
                "formula": row["scoring_formula"],
                "minimum_workout_minutes": row["minimum_workout_minutes"],
                "daily_workout_limit": row["daily_workout_limit"],
            }
        )

    def to_columns(self) -> dict[str, str | int | None]:
        return {
            "scoring_formula": self.formula.value,
            "minimum_workout_minutes": self.minimum_workout_minutes,
            "daily_workout_limit": self.daily_workout_limit,
        }


LEGACY_SCORING_RULES = ScoringRules()
SCORING_RULE_COLUMNS = tuple(LEGACY_SCORING_RULES.to_columns())
FORMULA_VERSIONS = {
    ScoringFormula.GYM_VOLUME: FORMULA_VERSION,
    ScoringFormula.WORKOUT_COUNT: "workout-count-v1",
    ScoringFormula.TRAINING_MINUTES: "training-minutes-v1",
}


def score_workout(
    rules: ScoringRules,
    *,
    activity_type: str,
    duration_us: int,
    volume_kg_reps: Decimal,
    body_weight_kg: Decimal | None,
) -> int | None:
    """Return the round's integer points, or None for an ineligible workout."""
    if (
        activity_type != "gym"
        or duration_us <= 0
        or duration_us < rules.minimum_workout_minutes * MICROSECONDS_PER_MINUTE
    ):
        return None
    if rules.formula is ScoringFormula.WORKOUT_COUNT:
        return 1
    if rules.formula is ScoringFormula.TRAINING_MINUTES:
        return duration_us // MICROSECONDS_PER_MINUTE or None
    if body_weight_kg is None:
        return None
    return calculate_score(volume_kg_reps, duration_us, body_weight_kg)
