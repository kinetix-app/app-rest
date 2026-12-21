"""Authenticated standings and league-scoped credited score history."""

from collections.abc import Awaitable
from datetime import date
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request

from app.core.auth.dependencies import CurrentUser
from app.db.session import DatabaseSession
from app.features.leagues.errors import LeagueNotFound, LegacyLeagueUnavailable
from app.features.leagues.router import LeagueId
from app.features.leagues.standings import get_standings
from app.features.leagues.standings_pages import (
    RoundNotFound,
    get_contributions_page,
    get_round_catalog,
    get_score_history,
    get_standings_page,
)
from app.features.leagues.standings_schemas import (
    ContributionsPage,
    MemberScoreHistory,
    RoundCatalog,
    StandingsPage,
    StandingsPageQuery,
)
from app.features.notifications.friend_push import deliver_friend_events

router = APIRouter(
    prefix="/leagues",
    tags=["leagues"],
    responses={
        404: {"description": "League, round or member not found"},
        409: {"description": "League calendar requires migration"},
    },
)
PageSize = Annotated[int, Query(ge=1, le=50)]


async def _league_read[T](result: Awaitable[T]) -> T:
    try:
        return await result
    except LeagueNotFound:
        raise HTTPException(404, "League not found") from None
    except RoundNotFound:
        raise HTTPException(404, "Round not found") from None
    except LegacyLeagueUnavailable:
        raise HTTPException(409, "Legacy league requires explicit calendar migration") from None


@router.get(
    "/{league_id}/standings",
    responses={
        404: {"description": "League not found"},
        409: {"description": "League calendar requires migration"},
    },
)
async def standings(league_id: LeagueId, user: CurrentUser, session: DatabaseSession):
    return await _league_read(get_standings(session, user.id, league_id))


@router.get(
    "/{league_id}/standings/rounds",
    responses={
        404: {"description": "League not found"},
        409: {"description": "League calendar requires migration"},
    },
)
async def standings_rounds(
    league_id: LeagueId, request: Request, user: CurrentUser, session: DatabaseSession
) -> RoundCatalog:
    catalog = await _league_read(get_round_catalog(session, user.id, league_id))
    await deliver_friend_events(session, request)
    return catalog


@router.get(
    "/{league_id}/standings/page",
    responses={
        404: {"description": "League or round not found"},
        409: {"description": "League calendar requires migration"},
    },
)
async def standings_page(
    league_id: LeagueId,
    user: CurrentUser,
    session: DatabaseSession,
    query: Annotated[StandingsPageQuery, Query()],
) -> StandingsPage:
    return await _league_read(get_standings_page(session, user.id, league_id, query))


@router.get(
    "/{league_id}/standings/contributions",
    response_model_exclude_unset=True,
    responses={
        404: {"description": "League, round or member not found"},
        409: {"description": "League calendar requires migration"},
    },
)
async def standings_contributions(
    league_id: LeagueId,
    user: CurrentUser,
    session: DatabaseSession,
    query: Annotated[StandingsPageQuery, Query()],
) -> ContributionsPage:
    return await _league_read(get_contributions_page(session, user.id, league_id, query))


@router.get(
    "/{league_id}/members/{member_id}/score-history",
    response_model_exclude_unset=True,
    responses={
        404: {"description": "League, round or member not found"},
        409: {"description": "League calendar requires migration"},
    },
)
async def member_score_history(
    league_id: LeagueId,
    member_id: LeagueId,
    user: CurrentUser,
    session: DatabaseSession,
    before: date | None = None,
    before_session_id: Annotated[int | None, Query(gt=0, le=2**63 - 1)] = None,
    limit: PageSize = 20,
) -> MemberScoreHistory:
    if before_session_id is not None and before is None:
        raise HTTPException(422, "Supply the before date with before_session_id")
    return await _league_read(
        get_score_history(session, user.id, league_id, member_id, before, before_session_id, limit)
    )
