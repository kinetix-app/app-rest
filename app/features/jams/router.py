"""Jam routes: create, share a link, open it, join, end and fetch the shared workout."""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Request, WebSocket

from app.core.auth.dependencies import CurrentUser
from app.db.session import DatabaseSession
from app.features.jams import service, socket
from app.features.jams.errors import (
    JamActionForbidden,
    JamClosed,
    JamLinkNotFound,
    JamNotFound,
    JamNotFriends,
    JamRoutineUnavailable,
    JamWorkoutUnavailable,
)
from app.features.jams.live import JamEvent, publish
from app.features.jams.schemas import (
    JamCreate,
    JamCreated,
    JamDetail,
    JamInvitation,
    JamLink,
    JamList,
    JamProgress,
)
from app.features.notifications.friend_push import deliver_friend_events
from app.features.posts.schemas import WorkoutTemplate

router = APIRouter(prefix="/jams", tags=["jams"])
invitation_router = APIRouter(prefix="/jam-invitations", tags=["jams"])
# The socket authenticates its first message itself, so it is mounted without the HTTP-only
# security dependency the other API routes share.
live_router = APIRouter(prefix="/jams", tags=["jams"])
JamId = Annotated[int, Path(gt=0, le=2**63 - 1)]
Token = Annotated[str, Path(min_length=1, max_length=128)]

JAM_NOT_FOUND = "Jam not found"
JAM_CLOSED = "This Jam has ended"
CREATOR_ONLY = "Only the Jam creator can do this"
LINK_NOT_FOUND = "Jam link not found"
FRIENDS_ONLY = "Only friends of the Jam creator can join"
NOT_FOUND = {404: {"description": JAM_NOT_FOUND}}
CREATOR_ACTION = {
    404: {"description": JAM_NOT_FOUND},
    403: {"description": CREATOR_ONLY},
}
LINK_ERRORS = {
    404: {"description": LINK_NOT_FOUND},
    410: {"description": JAM_CLOSED},
    403: {"description": FRIENDS_ONLY},
}


@router.post(
    "",
    status_code=201,
    responses={422: {"description": "Choose one of your routines with at least one exercise"}},
)
async def post_jam(data: JamCreate, user: CurrentUser, session: DatabaseSession) -> JamCreated:
    """Create a Jam on one of your routines and get its first link."""
    try:
        return await service.create_jam(session, user.id, data.routine_id)
    except JamRoutineUnavailable:
        raise HTTPException(422, "Choose one of your routines with at least one exercise") from None


@router.get("")
async def get_jams(user: CurrentUser, session: DatabaseSession) -> JamList:
    return await service.list_jams(session, user.id)


@router.get("/{jam_id}", responses=NOT_FOUND)
async def get_jam(jam_id: JamId, user: CurrentUser, session: DatabaseSession) -> JamDetail:
    try:
        return await service.get_jam(session, user.id, jam_id)
    except JamNotFound:
        raise HTTPException(404, JAM_NOT_FOUND) from None


@router.get("/{jam_id}/progress", responses=NOT_FOUND)
async def get_progress(jam_id: JamId, user: CurrentUser, session: DatabaseSession) -> JamProgress:
    """Sets each participant has confirmed so far, live while they train."""
    try:
        return await service.get_progress(session, user.id, jam_id)
    except JamNotFound:
        raise HTTPException(404, JAM_NOT_FOUND) from None


@router.post(
    "/{jam_id}/links",
    status_code=201,
    responses={**CREATOR_ACTION, 410: {"description": JAM_CLOSED}},
)
async def post_link(jam_id: JamId, user: CurrentUser, session: DatabaseSession) -> JamLink:
    """Another link to an open Jam; earlier links keep working."""
    try:
        return await service.create_link(session, user.id, jam_id)
    except JamNotFound:
        raise HTTPException(404, JAM_NOT_FOUND) from None
    except JamActionForbidden:
        raise HTTPException(403, CREATOR_ONLY) from None
    except JamClosed:
        raise HTTPException(410, JAM_CLOSED) from None


@router.post("/{jam_id}/end", responses=NOT_FOUND)
async def post_end(
    jam_id: JamId, request: Request, user: CurrentUser, session: DatabaseSession
) -> JamDetail:
    """End the Jam for everyone. Any participant may; unfinished workouts are kept."""
    try:
        result = await service.end_jam(session, user.id, jam_id)
    except JamNotFound:
        raise HTTPException(404, JAM_NOT_FOUND) from None
    publish(request, JamEvent(jam_id=jam_id, kind="jam"))
    await deliver_friend_events(session, request)
    return result


@live_router.websocket("/{jam_id}/live")
async def jam_live(websocket: WebSocket, jam_id: JamId) -> None:
    """Live Jam updates for participants; see app/features/jams/socket.py for the protocol."""
    await socket.serve(websocket, jam_id)


@router.get(
    "/{jam_id}/workout",
    responses={
        404: {"description": "Jam not found or its workout is no longer available"},
        410: {"description": JAM_CLOSED},
    },
)
async def get_workout(
    jam_id: JamId, user: CurrentUser, session: DatabaseSession
) -> WorkoutTemplate:
    """The Jam's workout for the caller to start, with their unavailable exercises skipped."""
    try:
        return await service.get_workout(session, user.id, jam_id)
    except JamNotFound:
        raise HTTPException(404, JAM_NOT_FOUND) from None
    except JamWorkoutUnavailable:
        raise HTTPException(404, "This Jam's workout is no longer available") from None
    except JamClosed:
        raise HTTPException(410, JAM_CLOSED) from None


@invitation_router.get("/{token}", responses=LINK_ERRORS)
async def get_invitation(
    token: Token, user: CurrentUser, session: DatabaseSession
) -> JamInvitation:
    try:
        return await service.preview_invitation(session, user.id, token)
    except JamLinkNotFound:
        raise HTTPException(404, LINK_NOT_FOUND) from None
    except JamClosed:
        raise HTTPException(410, JAM_CLOSED) from None
    except JamNotFriends:
        raise HTTPException(403, FRIENDS_ONLY) from None


@invitation_router.post("/{token}/join", responses=LINK_ERRORS)
async def post_join(
    token: Token, request: Request, user: CurrentUser, session: DatabaseSession
) -> JamDetail:
    """Join the link's Jam. This never publishes a post or starts a workout."""
    try:
        result = await service.join_jam(session, user.id, token)
    except JamLinkNotFound:
        raise HTTPException(404, LINK_NOT_FOUND) from None
    except JamClosed:
        raise HTTPException(410, JAM_CLOSED) from None
    except JamNotFriends:
        raise HTTPException(403, FRIENDS_ONLY) from None
    publish(request, JamEvent(jam_id=result.id, kind="jam"))
    return result
