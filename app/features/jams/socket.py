"""WebSocket for live Jam updates (Kinetix-038).

Protocol, all JSON text frames:

1. The client connects to ``/api/v1/jams/{jam_id}/live`` and, within 10 seconds, sends
   ``{"type": "auth", "authorization": "<Authorization header value>"}``. Browsers cannot set
   headers on a WebSocket, and a first message keeps credentials out of URLs and access logs.
2. The server checks the credentials and that the account is a participant, then sends
   ``{"type": "snapshot", "jam": JamDetail, "progress": JamProgress}``. Clients reload with this
   snapshot after every (re)connection, so nothing missed while disconnected stays stale.
3. After a participant's draft is saved, discarded or finished, every connected participant
   gets ``{"type": "participant", "jam_id", "participant_id", "client_session_id",
   "session_id", "participant": JamProgressParticipant}`` with that person's persisted results.
4. Membership and Jam state changes (someone joins, the Jam ends) send
   ``{"type": "jam", "jam": JamDetail, "progress": JamProgress}``.
5. ``{"type": "ping"}`` is answered with ``{"type": "pong"}``.

Close codes: 4401 missing or invalid credentials, 4403 account denied, 4404 not a participant
or no such Jam, 1013 authentication temporarily unavailable.
"""

import asyncio
import contextlib
from typing import Any

from fastapi import WebSocket, WebSocketDisconnect
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.auth.dependencies import verify_authorization
from app.core.auth.types import AuthenticationUnavailable, InvalidCredentials
from app.features.accounts.service import AccountDenied, resolve_user
from app.features.jams import service
from app.features.jams.errors import JamNotFound
from app.features.jams.live import JamEvent, hub_of

AUTH_TIMEOUT_SECONDS = 10
UNAUTHORIZED = 4401
FORBIDDEN = 4403
NOT_FOUND = 4404
TRY_AGAIN_LATER = 1013


class _Closed(Exception):
    def __init__(self, code: int) -> None:
        self.code = code


async def _authenticate(websocket: WebSocket) -> int:
    """The local account ID of the socket's credentials."""
    try:
        message = await asyncio.wait_for(websocket.receive_json(), AUTH_TIMEOUT_SECONDS)
    except TimeoutError, ValueError, KeyError:
        raise _Closed(UNAUTHORIZED) from None
    if not isinstance(message, dict) or message.get("type") != "auth":
        raise _Closed(UNAUTHORIZED)
    authorization = message.get("authorization")
    if not isinstance(authorization, str):
        raise _Closed(UNAUTHORIZED)
    state = websocket.app.state
    try:
        identity = await verify_authorization(state, authorization)
    except InvalidCredentials:
        raise _Closed(UNAUTHORIZED) from None
    except AuthenticationUnavailable:
        raise _Closed(TRY_AGAIN_LATER) from None
    factory: async_sessionmaker[AsyncSession] = state.session_factory
    async with factory() as session:
        try:
            user = await resolve_user(session, identity)
        except AccountDenied:
            raise _Closed(FORBIDDEN) from None
        return user.id


async def _jam_message(factory, user_id: int, jam_id: int, kind: str) -> dict[str, Any]:
    async with factory() as session:
        jam = await service.get_jam(session, user_id, jam_id)
        progress = await service.get_progress(session, user_id, jam_id)
    return {
        "type": kind,
        "jam": jam.model_dump(mode="json"),
        "progress": progress.model_dump(mode="json"),
    }


async def _participant_message(
    factory, user_id: int, jam_id: int, event: JamEvent
) -> dict[str, Any] | None:
    async with factory() as session:
        progress = await service.get_progress(session, user_id, jam_id)
    participant = next(
        (item for item in progress.participants if item.person.id == event.user_id), None
    )
    if participant is None:
        return None
    return {
        "type": "participant",
        "jam_id": jam_id,
        "participant_id": event.user_id,
        "client_session_id": event.client_session_id,
        "session_id": event.session_id,
        "participant": participant.model_dump(mode="json"),
    }


async def serve(websocket: WebSocket, jam_id: int) -> None:
    await websocket.accept()
    factory: async_sessionmaker[AsyncSession] = websocket.app.state.session_factory
    hub = hub_of(websocket)
    queue = None
    try:
        user_id = await _authenticate(websocket)
        # Subscribe before loading the snapshot so no change falls between the two.
        queue = hub.subscribe(jam_id)
        try:
            snapshot = await _jam_message(factory, user_id, jam_id, "snapshot")
        except JamNotFound:
            raise _Closed(NOT_FOUND) from None
        send_lock = asyncio.Lock()

        async def send(message: dict[str, Any]) -> None:
            async with send_lock:
                await websocket.send_json(message)

        await send(snapshot)

        async def deliver() -> None:
            while True:
                event = await queue.get()
                if event.kind == "participant":
                    message = await _participant_message(factory, user_id, jam_id, event)
                else:
                    message = await _jam_message(factory, user_id, jam_id, "jam")
                if message is not None:
                    await send(message)

        async def listen() -> None:
            while True:
                try:
                    message = await websocket.receive_json()
                except ValueError:
                    continue  # Ignore frames that are not JSON.
                if isinstance(message, dict) and message.get("type") == "ping":
                    await send({"type": "pong"})

        tasks = [asyncio.create_task(deliver()), asyncio.create_task(listen())]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        for task in done:
            error = task.exception()
            if error is not None and not isinstance(error, WebSocketDisconnect):
                raise error
    except _Closed as closed:
        with contextlib.suppress(RuntimeError, WebSocketDisconnect):
            await websocket.close(code=closed.code)
    except WebSocketDisconnect:
        pass
    finally:
        if queue is not None:
            hub.unsubscribe(jam_id, queue)
