"""Authenticated result reads and explicit acknowledgement after display."""

from datetime import datetime

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel

from app.core.auth.dependencies import CurrentUser
from app.db.session import DatabaseSession
from app.features.leagues.errors import LeagueNotFound, LegacyLeagueUnavailable
from app.features.leagues.results import (
    acknowledge_result,
    list_shareable_results,
    pending_results,
    read_saved_result,
    reveal_penalty,
)
from app.features.leagues.router import LeagueId
from app.features.notifications.friend_push import deliver_friend_events

router = APIRouter(prefix="/leagues", tags=["leagues"])


@router.get("/results/by-id/{result_id}")
async def result_detail(
    result_id: LeagueId, user: CurrentUser, session: DatabaseSession, penalty: bool = False
):
    try:
        return await read_saved_result(session, user.id, result_id, penalty=penalty)
    except LeagueNotFound, LegacyLeagueUnavailable:
        raise HTTPException(404, "Result not found") from None


class RevealedPenalty(BaseModel):
    selected_index: int
    penalty: str


class LeagueRoundResultItem(BaseModel):
    result_id: int
    round_id: int
    start_at: datetime
    end_at: datetime
    author_score: str | None
    author_position: int | None
    author_is_loser: bool
    has_penalty: bool
    selected_penalty: str | None
    already_shared: bool


@router.get(
    "/{league_id}/results",
    responses={
        404: {"description": "League not found"},
        409: {"description": "League calendar requires migration"},
    },
)
async def saved_results(
    league_id: LeagueId, request: Request, user: CurrentUser, session: DatabaseSession
) -> list[LeagueRoundResultItem]:
    try:
        items = [
            LeagueRoundResultItem.model_validate(item)
            for item in await list_shareable_results(session, user.id, league_id)
        ]
        await deliver_friend_events(session, request)
        return items
    except LeagueNotFound:
        raise HTTPException(404, "League not found") from None
    except LegacyLeagueUnavailable:
        raise HTTPException(409, "Legacy league requires explicit calendar migration") from None


@router.get(
    "/{league_id}/results/pending",
    responses={
        404: {"description": "League not found"},
        409: {"description": "League calendar requires migration"},
    },
)
async def pending(
    league_id: LeagueId, request: Request, user: CurrentUser, session: DatabaseSession
):
    try:
        results = await pending_results(session, user.id, league_id)
        await deliver_friend_events(session, request)
        return results
    except LeagueNotFound:
        raise HTTPException(404, "League not found") from None
    except LegacyLeagueUnavailable:
        raise HTTPException(409, "Legacy league requires explicit calendar migration") from None


@router.post(
    "/{league_id}/results/{result_id}/spin",
    responses={
        404: {"description": "Penalty result not found"},
        409: {"description": "League calendar requires migration"},
    },
)
async def spin(
    league_id: LeagueId, result_id: LeagueId, user: CurrentUser, session: DatabaseSession
) -> RevealedPenalty:
    try:
        return RevealedPenalty.model_validate(
            await reveal_penalty(session, user.id, league_id, result_id)
        )
    except LeagueNotFound:
        raise HTTPException(404, "Penalty result not found") from None
    except LegacyLeagueUnavailable:
        raise HTTPException(409, "Legacy league requires explicit calendar migration") from None


@router.post(
    "/{league_id}/results/{result_id}/acknowledge",
    status_code=204,
    responses={
        404: {"description": "Result not found"},
        409: {"description": "League calendar requires migration"},
    },
)
async def acknowledge(
    league_id: LeagueId, result_id: LeagueId, user: CurrentUser, session: DatabaseSession
):
    try:
        await acknowledge_result(session, user.id, league_id, result_id)
        return Response(status_code=204)
    except LeagueNotFound:
        raise HTTPException(404, "Result not found") from None
    except LegacyLeagueUnavailable:
        raise HTTPException(409, "Legacy league requires explicit calendar migration") from None
