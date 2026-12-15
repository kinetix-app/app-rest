"""Public posts API contracts, separate from persistence metadata."""

from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from app.features.leagues.calendar import RoundFrequency
from app.features.leagues.scoring_rules import ScoringRules
from app.features.posts.models import FileType, PostType, PostVisibility
from app.features.training.schemas import ExerciseResponse

MAX_POST_CAPTION = 160
MAX_POST_DESCRIPTION = 2200
FEED_DESCRIPTION_LIMIT = 150
MAX_COMMENT_TEXT = 1000


class PostAuthor(BaseModel):
    id: int
    display_name: str | None
    # Load the photo from GET /api/v1/people/{id}/picture when true.
    has_picture: bool = False


class WorkoutJam(BaseModel):
    """The Jam a workout was done in, with the other people who joined it."""

    id: int
    title: str
    partners: list[PostAuthor]


class WorkoutSummary(BaseModel):
    """Deterministic totals of the shared completed workout."""

    session_id: int
    title: str
    activity_type: str
    started_at: datetime
    ended_at: datetime
    duration_seconds: int
    exercise_count: int
    set_count: int
    total_reps: int
    # Sum of reps x weight_kg over recorded sets, rounded half-up to 0.01 kg.
    total_volume_kg: Decimal
    exercises: list[str]
    # Set when the workout was done in a Jam. On posts it appears only when the author chose
    # to show it; in workout options it lets the composer offer that choice.
    jam: WorkoutJam | None = None


class WorkoutOptions(BaseModel):
    items: list[WorkoutSummary]
    selected: WorkoutSummary | None


class WorkoutSet(BaseModel):
    set_number: int
    reps: int | None
    weight_kg: Decimal | None
    duration_seconds: int | None
    distance_km: Decimal | None


class WorkoutExercise(BaseModel):
    exercise_id: int
    name: str
    image_url: str | None
    sets: list[WorkoutSet]


class WorkoutDetail(WorkoutSummary):
    """Everything the author recorded in the shared workout, in the order it was done."""

    detailed_exercises: list[WorkoutExercise]


class CollaboratorWorkout(BaseModel):
    """One participant's own completed workout in a collaborative Jam post."""

    person: PostAuthor
    is_author: bool
    workout: WorkoutDetail


class CollaboratorWorkouts(BaseModel):
    # The post author first, then the other participants who finished, in joining order.
    items: list[CollaboratorWorkout]


class UnsavedCustomExercise(BaseModel):
    id: int
    name: str


class WorkoutTemplateExercise(BaseModel):
    exercise: ExerciseResponse
    sets: list[WorkoutSet]


class WorkoutTemplate(BaseModel):
    title: str
    exercises: list[WorkoutTemplateExercise]
    skipped_exercises: list[str]
    unsaved_custom_exercises: list[UnsavedCustomExercise] = Field(default_factory=list)


class LeagueResultStanding(BaseModel):
    user_id: int
    display_name: str | None
    score: str
    position: int
    is_loser: bool


class LeagueResultSummary(BaseModel):
    """Immutable round result summary hydrated from the saved league_result snapshot."""

    result_id: int
    league_id: int
    league_name: str
    round_id: int
    round_frequency: RoundFrequency
    scoring_rules: ScoringRules
    start_at: datetime
    end_at: datetime
    timezone: str | None
    author_score: str | None
    author_position: int | None
    author_is_loser: bool
    participant_count: int
    loser_user_ids: list[int]
    loser_names: list[str]
    standings: list[LeagueResultStanding]
    selected_penalty: str | None


class LeagueResultOptions(BaseModel):
    items: list[LeagueResultSummary]
    selected: LeagueResultSummary | None
    selected_already_shared: bool = False


class PostMedia(BaseModel):
    id: int
    type: FileType
    order: int
    # Authenticated API path; the private bucket URL is never exposed.
    url: str


class PostResponse(BaseModel):
    id: int
    caption: str
    description: str
    description_truncated: bool = False
    text: str = Field(deprecated=True, description="Legacy alias of description")
    visibility: PostVisibility
    type: PostType
    created_at: datetime
    author: PostAuthor
    workout: WorkoutSummary | None
    league_id: int | None = None
    league_name: str | None = None
    league_result: LeagueResultSummary | None = None
    media: list[PostMedia]
    like_count: int
    comment_count: int
    liked_by_me: bool
    is_mine: bool


class PostUpdate(BaseModel):
    """Author edit of a published post's text; omitted fields keep their current value.

    The shared workout, photos and visibility stay as published.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    caption: str | None = Field(default=None, max_length=MAX_POST_CAPTION)
    description: str | None = Field(default=None, max_length=MAX_POST_DESCRIPTION)


class PostPage(BaseModel):
    items: list[PostResponse]
    # Pass as before_id to fetch the next (older) page; null when there are no more posts.
    next_before_id: int | None


class LikeResponse(BaseModel):
    liked: bool
    like_count: int


class CommentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    comment: str = Field(min_length=1, max_length=MAX_COMMENT_TEXT)


class CommentResponse(BaseModel):
    id: int
    post_id: int
    author: PostAuthor
    comment: str
    created_at: datetime
    is_mine: bool


class CommentPage(BaseModel):
    items: list[CommentResponse]
    # Pass as after_id to fetch the next (newer) page; null when there are no more comments.
    next_after_id: int | None
