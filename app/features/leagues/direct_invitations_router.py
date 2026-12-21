"""Authenticated direct friend-invitation endpoints for private leagues."""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Request, Response

from app.core.auth.dependencies import CurrentUser
from app.db.session import DatabaseSession
from app.features.leagues import direct_invitations
from app.features.leagues.direct_invitations import (
    DirectInvitationAlreadyMember,
    DirectInvitationClosed,
    DirectInvitationCreate,
    DirectInvitationNotFound,
    DirectInvitationNotFriends,
    DirectLeagueInvitation,
    InvitableFriend,
)
from app.features.leagues.errors import LeagueForbidden, LeagueNotFound
from app.features.leagues.schemas import LeagueDetail
from app.features.notifications.friend_push import deliver_friend_events

LEAGUE_NOT_FOUND = "League not found"
LEAGUE_ADMIN_REQUIRED = "League administrator required"
FRIENDS_ONLY = "Only existing friends can be invited"
ALREADY_MEMBER = "This friend is already a member of the league"
INVITATION_NOT_FOUND = "Invitation not found"
INVITATION_CLOSED = "This invitation is no longer pending"

EntityId = Annotated[int, Path(gt=0, le=2**63 - 1)]

league_direct_router = APIRouter(prefix="/leagues", tags=["leagues"])
me_league_invitations_router = APIRouter(prefix="/me/league-invitations", tags=["leagues"])


@league_direct_router.get(
    "/{league_id}/invitable-friends",
    responses={
        403: {"description": LEAGUE_ADMIN_REQUIRED},
        404: {"description": LEAGUE_NOT_FOUND},
    },
)
async def get_invitable_friends(
    league_id: EntityId, user: CurrentUser, session: DatabaseSession
) -> list[InvitableFriend]:
    try:
        return await direct_invitations.list_invitable_friends(session, user.id, league_id)
    except LeagueNotFound:
        raise HTTPException(404, LEAGUE_NOT_FOUND) from None
    except LeagueForbidden:
        raise HTTPException(403, LEAGUE_ADMIN_REQUIRED) from None


@league_direct_router.post(
    "/{league_id}/direct-invitations",
    status_code=201,
    responses={
        403: {"description": "Administrator and existing friendship required"},
        404: {"description": LEAGUE_NOT_FOUND},
        409: {"description": ALREADY_MEMBER},
    },
)
async def post_direct_invitation(
    league_id: EntityId,
    data: DirectInvitationCreate,
    request: Request,
    user: CurrentUser,
    session: DatabaseSession,
) -> DirectLeagueInvitation:
    try:
        result = await direct_invitations.send_direct_invitation(
            session, user.id, league_id, data.user_id
        )
        await deliver_friend_events(session, request)
        return result
    except LeagueNotFound:
        raise HTTPException(404, LEAGUE_NOT_FOUND) from None
    except LeagueForbidden:
        raise HTTPException(403, LEAGUE_ADMIN_REQUIRED) from None
    except DirectInvitationNotFriends:
        raise HTTPException(403, FRIENDS_ONLY) from None
    except DirectInvitationAlreadyMember:
        raise HTTPException(409, ALREADY_MEMBER) from None


@me_league_invitations_router.get("")
async def list_my_league_invitations(
    user: CurrentUser, session: DatabaseSession
) -> list[DirectLeagueInvitation]:
    return await direct_invitations.list_incoming_invitations(session, user.id)


@me_league_invitations_router.get(
    "/{invitation_id}",
    responses={404: {"description": INVITATION_NOT_FOUND}},
)
async def get_my_league_invitation(
    invitation_id: EntityId, user: CurrentUser, session: DatabaseSession
) -> DirectLeagueInvitation:
    try:
        return await direct_invitations.get_incoming_invitation(session, user.id, invitation_id)
    except DirectInvitationNotFound:
        raise HTTPException(404, INVITATION_NOT_FOUND) from None


@me_league_invitations_router.post(
    "/{invitation_id}/accept",
    responses={
        404: {"description": INVITATION_NOT_FOUND},
        409: {"description": INVITATION_CLOSED},
    },
)
async def accept_my_league_invitation(
    invitation_id: EntityId, user: CurrentUser, session: DatabaseSession, request: Request
) -> LeagueDetail:
    try:
        result = await direct_invitations.accept_direct_invitation(session, user.id, invitation_id)
        await deliver_friend_events(session, request)
        return result
    except DirectInvitationNotFound:
        raise HTTPException(404, INVITATION_NOT_FOUND) from None
    except DirectInvitationClosed:
        raise HTTPException(409, INVITATION_CLOSED) from None


@me_league_invitations_router.post(
    "/{invitation_id}/decline",
    status_code=204,
    responses={
        404: {"description": INVITATION_NOT_FOUND},
        409: {"description": INVITATION_CLOSED},
    },
)
async def decline_my_league_invitation(
    invitation_id: EntityId, user: CurrentUser, session: DatabaseSession
) -> Response:
    try:
        await direct_invitations.decline_direct_invitation(session, user.id, invitation_id)
    except DirectInvitationNotFound:
        raise HTTPException(404, INVITATION_NOT_FOUND) from None
    except DirectInvitationClosed:
        raise HTTPException(409, INVITATION_CLOSED) from None
    return Response(status_code=204)
