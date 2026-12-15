"""Public Jam API contracts."""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.features.posts.schemas import WorkoutExercise

EntityId = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]


class JamCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    routine_id: EntityId


class JamPerson(BaseModel):
    id: int
    display_name: str | None
    # Load the photo from GET /api/v1/people/{id}/picture when true.
    has_picture: bool = False


class JamParticipant(BaseModel):
    person: JamPerson
    joined_at: datetime
    # True once the participant finished their own workout for this Jam.
    finished: bool


class JamSummary(BaseModel):
    id: int
    title: str
    creator: JamPerson
    created_at: datetime
    expires_at: datetime
    ended_at: datetime | None
    # The participant who ended the Jam for everyone (Kinetix-043); null if open or expired.
    ended_by: JamPerson | None
    # Why a closed Jam closed: ended_by_participant, everyone_finished or expired; null if open.
    end_reason: Literal["ended_by_participant", "everyone_finished", "expired"] | None
    # Joining, sharing links and starting the workout require an open Jam.
    is_open: bool
    is_creator: bool
    participant_count: int


class JamDetail(JamSummary):
    participants: list[JamParticipant]
    # The caller's own completed workout for this Jam, if any.
    my_session_id: int | None


class JamList(BaseModel):
    items: list[JamSummary]


class JamLink(BaseModel):
    # Shown once; only its hash is stored. Share it as the app's /jam/{token} link.
    token: str
    expires_at: datetime


class JamCreated(BaseModel):
    jam: JamDetail
    link: JamLink


class JamInvitation(BaseModel):
    jam_id: int
    title: str
    creator: JamPerson
    participant_count: int
    expires_at: datetime
    already_joined: bool


class JamProgressParticipant(BaseModel):
    person: JamPerson
    # joined: no workout yet; training: confirmed sets of their workout in progress;
    # finished: their completed workout for this Jam.
    status: Literal["joined", "training", "finished"]
    exercises: list[WorkoutExercise]


class JamProgress(BaseModel):
    participants: list[JamProgressParticipant]
