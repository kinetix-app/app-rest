"""Public training API contracts, separate from persistence metadata."""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

from app.features.training.units import WeightUnit, canonical_weight

EntityId = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]


class InputModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class WeightInput(InputModel):
    value: Decimal = Field(gt=0, max_digits=16, decimal_places=8, allow_inf_nan=False)
    unit: WeightUnit

    @field_validator("value", mode="before")
    @classmethod
    def decimal_text(cls, value):
        if not isinstance(value, str):
            raise ValueError("Weight value must be decimal text")
        return value

    @model_validator(mode="after")
    def valid_mass(self) -> Self:
        canonical_weight(self.value, self.unit)
        return self


class WeightResponse(BaseModel):
    value: Decimal
    unit: WeightUnit


class PlannedSet(InputModel):
    reps: int | None = Field(default=None, strict=True, ge=1, le=2**31 - 1)
    weight_kg: Decimal | None = Field(
        default=None, gt=0, max_digits=8, decimal_places=2, allow_inf_nan=False
    )
    weight: WeightInput | None = None
    duration_seconds: int | None = Field(default=None, strict=True, ge=0, le=2**31 - 1)
    distance_km: Decimal | None = Field(
        default=None, ge=0, max_digits=8, decimal_places=2, allow_inf_nan=False
    )

    @model_validator(mode="after")
    def one_mass(self) -> Self:
        if self.weight is not None and self.weight_kg is not None:
            raise ValueError("Supply only one of weight or weight_kg")
        return self

    def canonical_kg(self) -> Decimal | None:
        if self.weight is not None:
            return canonical_weight(self.weight.value, self.weight.unit)
        if self.weight_kg is not None:
            return canonical_weight(self.weight_kg, "kg")
        return None

    def validate_activity(self, activity_type: str, *, incomplete: bool = False) -> None:
        gym_values = self.reps is not None or self.weight is not None or self.weight_kg is not None
        cardio_values = self.duration_seconds is not None or self.distance_km is not None
        if activity_type == "cardio":
            valid = not gym_values and (
                incomplete or (self.duration_seconds is not None and self.distance_km is not None)
            )
        else:
            valid = not cardio_values and (
                incomplete or (self.reps is not None and self.canonical_kg() is not None)
            )
        if not valid:
            raise ValueError("Set measurements do not match the exercise activity type")


class ExerciseSelection(InputModel):
    exercise_id: EntityId
    sets: list[PlannedSet] | None = Field(default=None, max_length=100)

    @model_validator(mode="after")
    def validate_sets(self) -> Self:
        if "sets" in self.model_fields_set and self.sets is None:
            raise ValueError("Sets cannot be null; omit to preserve or use [] to clear")
        return self


class ExerciseSelectionPatch(ExerciseSelection):
    id: EntityId | None = None


class RoutineCreate(InputModel):
    notes: str | None = Field(default=None, max_length=1000)
    name: str = Field(min_length=1, max_length=150)
    exercises: list[ExerciseSelection] = Field(min_length=1, max_length=500)


class RoutinePatch(InputModel):
    notes: str | None = Field(default=None, max_length=1000)
    name: str | None = Field(default=None, min_length=1, max_length=150)
    exercises: list[ExerciseSelectionPatch] | None = Field(
        default=None, min_length=1, max_length=500
    )

    @model_validator(mode="after")
    def validate_changes(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("Supply name, notes or exercises")
        if any(getattr(self, key) is None for key in self.model_fields_set - {"notes"}):
            raise ValueError("Name and exercises cannot be null")
        if self.exercises is not None:
            ids = [item.id for item in self.exercises if item.id is not None]
            if len(ids) != len(set(ids)):
                raise ValueError("Routine slot IDs must be unique")
        return self


class ExerciseCreator(BaseModel):
    id: int
    display_name: str | None = None


class ExerciseResponse(BaseModel):
    id: int
    activity_type: str
    name: str
    overview: str | None
    body_parts: list[str] | None
    equipments: list[str] | None
    exercise_types: list[str] | None
    target_muscles: list[str] | None
    secondary_muscles: list[str] | None
    instructions: list[str] | None
    exercise_tips: list[str] | None
    variations: list[str] | None
    keywords: list[str] | None
    difficulty: str | None
    image_url: str | None
    image_urls: dict[str, str] | None
    video_url: str | None
    gif_urls: dict[str, str] | None
    bookmarked: bool = False
    is_custom: bool = False
    form_check: bool = False
    creator: ExerciseCreator | None = None
    is_creator: bool = False


class SetResponse(BaseModel):
    set_number: int
    reps: int | None
    weight_kg: Decimal | None
    weight: WeightResponse | None = None
    duration_seconds: int | None
    distance_km: Decimal | None


class ExerciseHistoryItem(BaseModel):
    session_id: int
    started_at: AwareDatetime
    ended_at: AwareDatetime
    name: str
    activity_type: str
    sets: list[SetResponse]


class ExerciseHistoryPage(BaseModel):
    items: list[ExerciseHistoryItem]
    limit: int
    offset: int


class RoutineExerciseResponse(BaseModel):
    id: int
    exercise_order: int
    exercise: ExerciseResponse
    notes: str | None
    default_sets: list[SetResponse]
    sets: list[SetResponse]
    sets_source: Literal["routine", "latest_session"]


class RoutineSummary(BaseModel):
    id: int
    name: str
    notes: str | None
    exercise_count: int
    last_performed_at: AwareDatetime | None
    activity_type: Literal["gym"] = "gym"
    image_url: str | None


class RoutineResponse(RoutineSummary):
    exercises: list[RoutineExerciseResponse]


class RoutinePage(BaseModel):
    items: list[RoutineSummary]
    limit: int
    offset: int


class ExerciseSummary(BaseModel):
    id: int
    name: str
    activity_type: str
    body_parts: list[str] | None
    target_muscles: list[str] | None
    equipments: list[str] | None
    image_url: str | None
    bookmarked: bool = False
    is_custom: bool = False
    form_check: bool = False


def _normalize_body_parts(values: list[str]) -> list[str]:
    seen: set[str] = set()
    normalized: list[str] = []
    for raw in values:
        item = raw.strip()
        if not item:
            raise ValueError("Body parts must not be blank")
        if len(item) > 100:
            raise ValueError("Body part name must be at most 100 characters")
        key = item.lower()
        if key not in seen:
            seen.add(key)
            normalized.append(item)
    return normalized


class CustomExerciseCreate(InputModel):
    name: str = Field(min_length=1, max_length=150)
    overview: str | None = Field(default=None, max_length=1000)
    activity_type: Literal["gym", "cardio"]
    body_parts: list[str] = Field(default_factory=list, max_length=30)

    @field_validator("overview", mode="after")
    @classmethod
    def blank_overview_as_none(cls, value: str | None) -> str | None:
        return value or None

    @field_validator("body_parts", mode="after")
    @classmethod
    def validate_body_parts(cls, value: list[str]) -> list[str]:
        return _normalize_body_parts(value)


class CustomExercisePatch(InputModel):
    name: str | None = Field(default=None, min_length=1, max_length=150)
    overview: str | None = Field(default=None, max_length=1000)
    activity_type: Literal["gym", "cardio"] | None = None
    body_parts: list[str] | None = Field(default=None, max_length=30)
    remove_picture: bool = False

    @field_validator("overview", mode="after")
    @classmethod
    def blank_overview_as_none(cls, value: str | None) -> str | None:
        return value or None

    @field_validator("body_parts", mode="after")
    @classmethod
    def validate_body_parts(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        return _normalize_body_parts(value)

    @model_validator(mode="after")
    def validate_non_null_fields(self) -> Self:
        for key in ("name", "activity_type", "body_parts"):
            if key in self.model_fields_set and getattr(self, key) is None:
                raise ValueError(f"{key} cannot be null")
        return self


class ExerciseBookmarkResponse(BaseModel):
    exercise_id: int
    bookmarked: bool


class MuscleGroupList(BaseModel):
    items: list[str]


class BodyPartList(BaseModel):
    items: list[str]


class ExercisePage(BaseModel):
    items: list[ExerciseSummary]
    limit: int
    offset: int


class CompletedSet(PlannedSet):
    pass


class CompletedExercise(InputModel):
    exercise_id: EntityId
    routine_exercise_id: SkipJsonSchema[EntityId | None] = Field(default=None, exclude=True)
    sets: list[CompletedSet] = Field(max_length=100)


class SessionCreate(InputModel):
    client_session_id: UUID
    routine_id: EntityId | None = None
    started_at: AwareDatetime
    ended_at: AwareDatetime
    exercises: list[CompletedExercise] = Field(max_length=500)

    @model_validator(mode="after")
    def ordered_events(self) -> Self:
        if self.ended_at < self.started_at:
            raise ValueError("Ended time must not precede start time")
        return self


class SessionUpdate(InputModel):
    title: str | None = Field(default=None, min_length=1, max_length=150)
    exercises: list[CompletedExercise] | None = Field(default=None, min_length=1, max_length=500)

    @model_validator(mode="after")
    def validate_changes(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("Supply title or exercises")
        if any(getattr(self, key) is None for key in self.model_fields_set):
            raise ValueError("Title and exercises cannot be null")
        if self.exercises is not None and not any(item.sets for item in self.exercises):
            raise ValueError("Record at least one set for an exercise")
        return self


class SessionExerciseResponse(BaseModel):
    id: int
    exercise_order: int
    exercise: ExerciseResponse
    sets: list[SetResponse]


class SessionResponse(BaseModel):
    id: int
    client_session_id: UUID | None
    routine_id: int | None
    title: str
    activity_type: str
    state: Literal["completed"] = "completed"
    started_at: datetime
    ended_at: datetime
    total_reps: int
    total_volume_kg: Decimal
    has_closed_league_round: bool = False
    exercises: list[SessionExerciseResponse]


class SessionPage(BaseModel):
    items: list[SessionResponse]
    limit: int
    offset: int


class DraftSet(PlannedSet):
    supplied_fields: SkipJsonSchema[set[str]] = Field(default_factory=set, exclude=True)

    @model_validator(mode="before")
    @classmethod
    def sanitize_unconfirmed(cls, value):
        if not isinstance(value, dict):
            return value
        value = dict(value)
        if "supplied_fields" in value:
            raise ValueError("Unexpected supplied_fields")
        keys = ("reps", "weight", "weight_kg", "duration_seconds", "distance_km")
        value["supplied_fields"] = {key for key in keys if value.get(key) is not None}
        if value.get("completed") is not False:
            return value
        for key in keys:
            if value.get(key) is None:
                continue
            try:
                PlannedSet.model_validate({key: value[key]})
            except ValueError:
                value[key] = None
        return value

    def validate_activity(self, activity_type: str, *, incomplete: bool = False) -> None:
        incompatible = (
            {"reps", "weight", "weight_kg"}
            if activity_type == "cardio"
            else {"duration_seconds", "distance_km"}
        )
        if self.supplied_fields & incompatible:
            raise ValueError("Set measurements do not match the exercise activity type")
        super().validate_activity(activity_type, incomplete=incomplete)

    client_id: UUID
    completed: bool = Field(strict=True)


class DraftExercise(InputModel):
    @model_validator(mode="before")
    @classmethod
    def discard_legacy_slot(cls, value):
        if isinstance(value, dict):
            return {key: item for key, item in value.items() if key != "routine_exercise_id"}
        return value

    client_id: UUID
    exercise_id: EntityId
    sets: list[DraftSet] = Field(max_length=100)

    @model_validator(mode="after")
    def unique_sets(self) -> Self:
        ids = [item.client_id for item in self.sets]
        if len(ids) != len(set(ids)):
            raise ValueError("Set client IDs must be unique")
        return self


class DraftSnapshot(InputModel):
    routine_id: EntityId | None = None
    # Jam the workout belongs to; the account must participate. Finishing links it there.
    jam_id: EntityId | None = None
    name: str = Field(min_length=1, max_length=150)
    started_at: AwareDatetime
    exercises: list[DraftExercise] = Field(max_length=500)

    @model_validator(mode="after")
    def valid_exercises(self) -> Self:
        ids = [item.client_id for item in self.exercises]
        if len(ids) != len(set(ids)):
            raise ValueError("Exercise client IDs must be unique")
        return self


class LegacyDraftWeight(BaseModel):
    value: Decimal
    unit: WeightUnit


class LegacyDraftSet(BaseModel):
    client_id: UUID
    reps: int | None = None
    weight: LegacyDraftWeight | None = None
    weight_kg: Decimal | None = None
    duration_seconds: int | None = None
    distance_km: Decimal | None = None
    completed: bool


class LegacyDraftExercise(BaseModel):
    client_id: UUID
    exercise_id: EntityId
    sets: list[LegacyDraftSet]


class DraftResponse(BaseModel):
    routine_id: EntityId | None = None
    jam_id: EntityId | None = None
    name: str
    started_at: AwareDatetime
    exercises: list[LegacyDraftExercise]
    client_session_id: UUID
    state: Literal["draft"] = "draft"


class DraftFinish(InputModel):
    ended_at: AwareDatetime
    update_routine: bool = Field(default=False, strict=True)


class ExerciseConfiguration(BaseModel):
    exercise_id: int
    sets: list[SetResponse]
