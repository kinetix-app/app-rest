"""Read the active penalty pool and schedule changes for the next round."""

from fastapi import APIRouter, HTTPException

from app.core.auth.dependencies import CurrentUser
from app.db.session import DatabaseSession
from app.features.leagues.errors import LeagueForbidden, LeagueNotFound, LegacyLeagueUnavailable
from app.features.leagues.penalties import PenaltyPoolView, read_pool, save_pool
from app.features.leagues.router import LeagueId
from app.features.leagues.schemas import PenaltyPoolUpdate

router = APIRouter(prefix="/leagues", tags=["leagues"])


@router.get("/{league_id}/penalty-pool")
async def get_penalty_pool(
    league_id: LeagueId, user: CurrentUser, session: DatabaseSession
) -> PenaltyPoolView:
    try:
        return await read_pool(session, user.id, league_id)
    except LeagueNotFound:
        raise HTTPException(404, "League not found") from None
    except LegacyLeagueUnavailable:
        raise HTTPException(409, "Legacy league requires explicit calendar migration") from None


@router.put("/{league_id}/penalty-pool")
async def set_penalty_pool(
    league_id: LeagueId, data: PenaltyPoolUpdate, user: CurrentUser, session: DatabaseSession
) -> PenaltyPoolView:
    try:
        return await save_pool(session, user.id, league_id, data.penalties)
    except LeagueNotFound:
        raise HTTPException(404, "League not found") from None
    except LeagueForbidden:
        raise HTTPException(403, "League administrator required") from None
    except LegacyLeagueUnavailable:
        raise HTTPException(409, "Legacy league requires explicit calendar migration") from None
