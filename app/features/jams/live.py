"""Live Jam updates (Kinetix-038).

Routes publish a small event after a Jam change is committed; each connected participant's
socket then reloads the persisted state it is allowed to see and sends it. Events never carry
the authoritative values themselves, so a dropped or reordered event cannot show stale results:
the next event or a reconnect reloads them.

The hub lives in the API process. Production runs one Uvicorn process; running more workers or
instances needs shared event infrastructure first, as the repository conventions require.
"""

import asyncio
import contextlib
from dataclasses import dataclass
from typing import Literal

from fastapi import Request, WebSocket

EventKind = Literal["participant", "jam"]

# A slow client that falls this far behind gets one full reload instead of every event.
QUEUE_SIZE = 64


@dataclass(frozen=True)
class JamEvent:
    jam_id: int
    kind: EventKind
    # The participant whose results changed, for participant events.
    user_id: int | None = None
    # The draft or completed workout holding those results.
    client_session_id: str | None = None
    session_id: int | None = None


RESYNC = JamEvent(jam_id=0, kind="jam")


class JamHub:
    def __init__(self) -> None:
        self._subscribers: dict[int, set[asyncio.Queue[JamEvent]]] = {}

    def subscribe(self, jam_id: int) -> asyncio.Queue[JamEvent]:
        queue: asyncio.Queue[JamEvent] = asyncio.Queue(QUEUE_SIZE)
        self._subscribers.setdefault(jam_id, set()).add(queue)
        return queue

    def unsubscribe(self, jam_id: int, queue: asyncio.Queue[JamEvent]) -> None:
        queues = self._subscribers.get(jam_id)
        if queues is None:
            return
        queues.discard(queue)
        if not queues:
            del self._subscribers[jam_id]

    def publish(self, event: JamEvent) -> None:
        for queue in tuple(self._subscribers.get(event.jam_id, ())):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                # Drop the backlog and ask that socket to reload everything once.
                while not queue.empty():
                    queue.get_nowait()
                queue.put_nowait(RESYNC)

    def subscriber_count(self, jam_id: int) -> int:
        return len(self._subscribers.get(jam_id, ()))


def hub_of(source: Request | WebSocket) -> JamHub:
    return source.app.state.jam_hub


def publish(source: Request | WebSocket, event: JamEvent) -> None:
    """Publish after the change is committed. Live delivery is best effort."""
    with contextlib.suppress(AttributeError):
        hub_of(source).publish(event)
