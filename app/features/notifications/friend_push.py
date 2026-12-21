"""Deliver only newly committed social and league events using the existing push transport."""

import logging

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.features.accounts.models import Profile
from app.features.notifications.sender import PushMessage, PushSender
from app.features.notifications.service import send_notification_to_user

logger = logging.getLogger("kinetix.notifications")


async def deliver_queued_push_events(
    events: list[tuple[int, int | None, str, int, str]],
    session_factory: async_sessionmaker[AsyncSession],
    push_sender: PushSender,
) -> None:
    for recipient, actor, kind, target, preview in events:
        try:
            name = None
            if actor is not None:
                async with session_factory() as lookup:
                    name = await lookup.scalar(
                        select(Profile.display_name).where(Profile.user_id == actor)
                    )
            if kind == "league":
                body = (
                    f"Round results are ready: {preview}" if preview else "Round results are ready"
                )
            else:
                action = {
                    "friend_request": "sent you a friend request",
                    "friend_accepted": "accepted your friend request",
                    "post_like": "liked your post",
                    "post_comment": "commented on your post",
                    "league_invitation": "invited you to a league",
                    "league_accepted": "accepted your league invitation",
                }[kind]
                body = f"{name or 'Someone'} {action}" + (f": {preview}" if preview else "")
            await send_notification_to_user(
                session_factory,
                push_sender,
                recipient,
                PushMessage(
                    title="Kinetix",
                    body=body,
                    data={
                        "kind": kind,
                        "actor_id": str(actor if actor is not None else 0),
                        "recipient_id": str(recipient),
                        "target_id": str(target),
                    },
                ),
            )
        except Exception:
            # A delivery failure must not undo the committed relationship or inbox record.
            logger.warning("Push delivery failed")


async def deliver_friend_events(session: AsyncSession, request: Request) -> None:
    events = session.info.pop("friend_push_events", [])
    if not events:
        return
    await deliver_queued_push_events(
        events, request.app.state.session_factory, request.app.state.push_sender
    )
