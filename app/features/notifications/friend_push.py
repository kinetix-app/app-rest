"""Deliver only newly committed friendship events using the existing push transport."""

import logging

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.accounts.models import Profile
from app.features.notifications.sender import PushMessage
from app.features.notifications.service import send_notification_to_user

logger = logging.getLogger("kinetix.notifications")


async def deliver_friend_events(session: AsyncSession, request: Request) -> None:
    events = session.info.pop("friend_push_events", [])
    for recipient, actor, kind, target, preview in events:
        try:
            async with request.app.state.session_factory() as lookup:
                name = await lookup.scalar(
                    select(Profile.display_name).where(Profile.user_id == actor)
                )
            action = {
                "friend_request": "sent you a friend request",
                "friend_accepted": "accepted your friend request",
                "post_like": "liked your post",
                "post_comment": "commented on your post",
            }[kind]
            await send_notification_to_user(
                request.app.state.session_factory,
                request.app.state.push_sender,
                recipient,
                PushMessage(
                    title="Kinetix",
                    body=f"{name or 'Someone'} {action}" + (f": {preview}" if preview else ""),
                    data={
                        "kind": kind,
                        "actor_id": str(actor),
                        "recipient_id": str(recipient),
                        "target_id": str(target),
                    },
                ),
            )
        except Exception:
            # A delivery failure must not undo the committed relationship or inbox record.
            logger.warning("Friendship push delivery failed")
