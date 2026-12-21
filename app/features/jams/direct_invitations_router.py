"""Authenticated direct friend-invitation endpoints for Jams."""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Request, Response

from app.core.auth.dependencies import CurrentUser
from app.db.session import DatabaseSession
from app.features.jams import direct_invitations
from app.features.jams.direct_invitations import (
    DirectJamInvitation,
    JamAlreadyParticipant,
    JamDirectInvitationClosed,
    JamDirectInvitationCreate,
    JamDirectInvitationNotFound,
    JamInvitableFriend,
)
from app.features.jams.errors import (
    JamActionForbidden,
    JamClosed,
    JamNotFound,
    JamNotFriends,
)
from app.features.jams.live import JamEvent, publish
from app.features.jams.schemas import JamDetail
from app.features.notifications.friend_push import deliver_friend_events

JAM_NOT_FOUND = "Jam not found"
JAM_CLOSED = "This Jam has ended"
CREATOR_ONLY = "Only the Jam creator can do this"
FRIENDS_ONLY = "Only existing friends can be invited"
ALREADY_JOINED = "This friend has already joined the Jam"
INVITATION_NOT_FOUND = "Jam invitation not found"
INVITATION_CLOSED = "This invitation is no longer pending"

EntityId = Annotated[int, Path(gt=0, le=2**63 - 1)]

jam_direct_router = APIRouter(prefix="/jams", tags=["jams"])
me_jam_invitations_router = APIRouter(prefix="/me/jam-invitations", tags=["jams"])


@jam_direct_router.get(
    "/{jam_id}/invitable-friends",
    responses={
        403: {"description": CREATOR_ONLY},
        404: {"description": JAM_NOT_FOUND},
        410: {"description": JAM_CLOSED},
    },
)
async def get_invitable_friends(
    jam_id: EntityId, user: CurrentUser, session: DatabaseSession
) -> list[JamInvitableFriend]:
    try:
        return await direct_invitations.list_invitable_friends(session, user.id, jam_id)
    except JamNotFound:
        raise HTTPException(404, JAM_NOT_FOUND) from None
    except JamActionForbidden:
        raise HTTPException(403, CREATOR_ONLY) from None
    except JamClosed:
        raise HTTPException(410, JAM_CLOSED) from None


@jam_direct_router.post(
    "/{jam_id}/direct-invitations",
    status_code=201,
    responses={
        403: {"description": "Creator and existing friendship required"},
        404: {"description": JAM_NOT_FOUND},
        409: {"description": ALREADY_JOINED},
        410: {"description": JAM_CLOSED},
    },
)
async def post_direct_invitation(
    jam_id: EntityId,
    data: JamDirectInvitationCreate,
    request: Request,
    user: CurrentUser,
    session: DatabaseSession,
) -> DirectJamInvitation:
    try:
        result = await direct_invitations.send_direct_invitation(
            session, user.id, jam_id, data.user_id
        )
    except JamNotFound:
        raise HTTPException(404, JAM_NOT_FOUND) from None
    except JamActionForbidden:
        raise HTTPException(403, CREATOR_ONLY) from None
    except JamClosed:
        raise HTTPException(410, JAM_CLOSED) from None
    except JamNotFriends:
        raise HTTPException(403, FRIENDS_ONLY) from None
    except JamAlreadyParticipant:
        raise HTTPException(409, ALREADY_JOINED) from None
    await deliver_friend_events(session, request)
    return result


@me_jam_invitations_router.get("")
async def list_my_jam_invitations(
    user: CurrentUser, session: DatabaseSession
) -> list[DirectJamInvitation]:
    return await direct_invitations.list_incoming_invitations(session, user.id)


@me_jam_invitations_router.get(
    "/{invitation_id}",
    responses={404: {"description": INVITATION_NOT_FOUND}},
)
async def get_my_jam_invitation(
    invitation_id: EntityId, user: CurrentUser, session: DatabaseSession
) -> DirectJamInvitation:
    try:
        return await direct_invitations.get_incoming_invitation(session, user.id, invitation_id)
    except JamDirectInvitationNotFound:
        raise HTTPException(404, INVITATION_NOT_FOUND) from None


@me_jam_invitations_router.post(
    "/{invitation_id}/accept",
    responses={
        403: {"description": "Only friends of the Jam creator can join"},
        404: {"description": INVITATION_NOT_FOUND},
        409: {"description": INVITATION_CLOSED},
        410: {"description": JAM_CLOSED},
    },
)
async def accept_my_jam_invitation(
    invitation_id: EntityId,
    request: Request,
    user: CurrentUser,
    session: DatabaseSession,
) -> JamDetail:
    try:
        result = await direct_invitations.accept_direct_invitation(session, user.id, invitation_id)
    except JamDirectInvitationNotFound:
        raise HTTPException(404, INVITATION_NOT_FOUND) from None
    except JamDirectInvitationClosed:
        raise HTTPException(409, INVITATION_CLOSED) from None
    except JamClosed:
        raise HTTPException(410, JAM_CLOSED) from None
    except JamNotFriends:
        raise HTTPException(403, "Only friends of the Jam creator can join") from None
    publish(request, JamEvent(jam_id=result.id, kind="jam"))
    return result


@me_jam_invitations_router.post(
    "/{invitation_id}/decline",
    status_code=204,
    responses={
        404: {"description": INVITATION_NOT_FOUND},
        409: {"description": INVITATION_CLOSED},
    },
)
async def decline_my_jam_invitation(
    invitation_id: EntityId, user: CurrentUser, session: DatabaseSession
) -> Response:
    try:
        await direct_invitations.decline_direct_invitation(session, user.id, invitation_id)
    except JamDirectInvitationNotFound:
        raise HTTPException(404, INVITATION_NOT_FOUND) from None
    except JamDirectInvitationClosed:
        raise HTTPException(409, INVITATION_CLOSED) from None
    return Response(status_code=204)
