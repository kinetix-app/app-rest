"""League standings and member score history page payloads."""

from collections.abc import Mapping
from datetime import date, datetime
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.features.leagues.calendar import RoundFrequency
from app.features.leagues.scoring_rules import ScoringFormula, ScoringRules


class StandingsPageQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    round_id: int | None = Field(default=None, gt=0, le=2**63 - 1)
    scoring_formula: ScoringFormula | None = None
    offset: int = Field(default=0, ge=0, le=2**53 - 1)
    limit: int = Field(default=20, ge=1, le=50)

    @model_validator(mode="after")
    def individual_or_cumulative(self) -> Self:
        if self.round_id is not None and self.scoring_formula is not None:
            raise ValueError("Choose either round_id or scoring_formula")
        return self


class RoundSummary(BaseModel):
    id: int
    start_at: datetime
    end_at: datetime
    round_frequency: RoundFrequency
    scoring_rules: ScoringRules


class RoundCatalog(BaseModel):
    timezone: str
    current_round_id: int
    rounds: list[RoundSummary]
    last_round_loser_user_ids: list[int] = Field(default_factory=list)
    last_round_loser_streaks: dict[int, int] = Field(default_factory=dict)


class StandingItem(BaseModel):
    user_id: int
    display_name: str | None
    picture_url: str | None
    score: str
    position: int


class StandingsPage(BaseModel):
    items: list[StandingItem]
    next_offset: int | None


class CalculationInputs(BaseModel):
    session_id: int
    volume_kg_reps: str | None
    duration_us: str
    body_weight_kg: str | None
    formula_version: str

    @classmethod
    def from_score(cls, score: Mapping[str, object]) -> Self:
        volume = score["volume_kg_reps"]
        weight = score["body_weight_kg"]
        return cls(
            session_id=score["session_id"],
            volume_kg_reps=str(volume) if volume is not None else None,
            duration_us=str(score["duration_us"]),
            body_weight_kg=str(weight) if weight is not None else None,
            formula_version=score["formula_version"],
        )


class MemberScoreItem(BaseModel):
    local_day: date
    round_id: int
    start_at: datetime
    end_at: datetime
    score: str
    session_id: int
    ended_at: datetime
    calculation: CalculationInputs | None = None


class MemberScoreHistory(BaseModel):
    items: list[MemberScoreItem]
    next_before: date | None
    next_before_session_id: int | None


class ContributionItem(MemberScoreItem):
    user_id: int
    display_name: str | None
    picture_url: str | None


class ContributionsPage(BaseModel):
    items: list[ContributionItem]
    next_offset: int | None
