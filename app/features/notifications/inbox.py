"""Account-owned inbox, independent of device registration and push delivery."""

from datetime import datetime
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import BigInteger, DateTime, ForeignKey, String, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.core.auth.dependencies import CurrentUser
from app.db.base import Base
from app.db.session import DatabaseSession
from app.features.accounts.models import Profile


class Notification(Base):
    __tablename__ = "in_app_notification"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    kind: Mapped[str] = mapped_column(String(32))
    target_id: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class NotificationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    actor_id: int | None
    actor_name: str | None
    kind: str
    target_id: int
    created_at: datetime
    read_at: datetime | None


async def record_notification(
    session: AsyncSession,
    recipient_id: int,
    actor_id: int | None,
    kind: Literal[
        "friend_request",
        "friend_accepted",
        "post_like",
        "post_comment",
        "league",
        "league_invitation",
        "league_accepted",
        "league_round_result",
        "league_penalty",
        "jam",
        "jam_invitation",
        "jam_ended",
    ],
    target_id: int,
    preview: str = "",
) -> None:
    """Participate in the event transaction; callers own commit/rollback."""
    if actor_id is None or recipient_id != actor_id:
        session.add(
            Notification(user_id=recipient_id, actor_id=actor_id, kind=kind, target_id=target_id)
        )
        if kind in (
            "friend_request",
            "friend_accepted",
            "post_like",
            "post_comment",
            "league_invitation",
            "league_accepted",
            "league_round_result",
            "league_penalty",
            "league",
            "jam_invitation",
            "jam_ended",
        ):
            session.info.setdefault("friend_push_events", []).append(
                (recipient_id, actor_id, kind, target_id, preview[:120])
            )


router = APIRouter(prefix="/me/notifications", tags=["notifications"])


@router.get("")
async def list_inbox(
    user: CurrentUser,
    session: DatabaseSession,
    before_id: int | None = Query(None, gt=0),
    limit: int = Query(30, ge=1, le=100),
) -> list[NotificationResponse]:
    query = (
        select(Notification, Profile.display_name)
        .outerjoin(Profile, Profile.user_id == Notification.actor_id)
        .where(Notification.user_id == user.id)
    )
    if before_id is not None:
        query = query.where(Notification.id < before_id)
    rows = (await session.execute(query.order_by(Notification.id.desc()).limit(limit))).all()
    return [
        NotificationResponse(
            id=n.id,
            actor_id=n.actor_id,
            actor_name=name,
            kind=n.kind,
            target_id=n.target_id,
            created_at=n.created_at,
            read_at=n.read_at,
        )
        for n, name in rows
    ]


@router.get("/unread-count")
async def unread_count(user: CurrentUser, session: DatabaseSession) -> int:
    return (
        await session.scalar(
            select(func.count())
            .select_from(Notification)
            .where(Notification.user_id == user.id, Notification.read_at.is_(None))
        )
        or 0
    )


@router.post("/read-all", status_code=204)
async def read_all(user: CurrentUser, session: DatabaseSession) -> None:
    await session.execute(
        update(Notification)
        .where(Notification.user_id == user.id, Notification.read_at.is_(None))
        .values(read_at=func.now())
    )
    await session.commit()


@router.post("/{notification_id}/read", status_code=204)
async def read_one(notification_id: int, user: CurrentUser, session: DatabaseSession) -> None:
    result = await session.execute(
        update(Notification)
        .where(Notification.user_id == user.id, Notification.id == notification_id)
        .values(read_at=func.coalesce(Notification.read_at, func.now()))
        .returning(Notification.id)
    )
    if result.scalar_one_or_none() is None:
        raise HTTPException(404, "Notification not found")
    await session.commit()
