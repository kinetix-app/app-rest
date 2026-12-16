"""Direct friend-only invitations to join a Jam."""

from datetime import UTC, datetime
from typing import Literal

import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.accounts.models import Profile, User
from app.features.jams import service
from app.features.jams.errors import (
    JamActionForbidden,
    JamClosed,
    JamError,
    JamNotFound,
    JamNotFriends,
)
from app.features.jams.models import jam, jam_direct_invitation, jam_participant
from app.features.jams.schemas import JamDetail, JamPerson
from app.features.notifications.inbox import record_notification
from app.features.social.service import friend_ids_query

users = User.__table__
profiles = Profile.__table__

DirectJamInvitationStatus = Literal["pending", "accepted", "declined"]


class JamDirectInvitationNotFound(JamError):
    pass


class JamAlreadyParticipant(JamError):
    pass


class JamDirectInvitationClosed(JamError):
    pass


class JamInvitableFriend(BaseModel):
    user: JamPerson
    pending_invitation: bool


class JamDirectInvitationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: int = Field(strict=True, gt=0, le=2**63 - 1)


class DirectJamInvitation(BaseModel):
    id: int
    jam_id: int
    title: str
    creator: JamPerson
    participant_count: int
    expires_at: datetime
    is_open: bool
    already_joined: bool
    status: DirectJamInvitationStatus
    created_at: datetime


def _active_friend_condition(caller_id: int):
    return sa.and_(
        users.c.status == "active",
        profiles.c.display_name.is_not(None),
        users.c.id.in_(friend_ids_query(caller_id)),
    )


async def list_invitable_friends(
    session: AsyncSession, user_id: int, jam_id: int
) -> list[JamInvitableFriend]:
    row = await service._jam_row(session, jam_id)
    if row is None or await service._membership(session, user_id, jam_id) is None:
        raise JamNotFound
    if row.creator_id != user_id:
        raise JamActionForbidden
    if not service._is_open(row, datetime.now(UTC)):
        raise JamClosed

    already_in_jam = sa.exists().where(
        jam_participant.c.jam_id == jam_id,
        jam_participant.c.user_id == users.c.id,
    )
    pending_exists = sa.exists().where(
        jam_direct_invitation.c.jam_id == jam_id,
        jam_direct_invitation.c.recipient_id == users.c.id,
        jam_direct_invitation.c.responded_at.is_(None),
    )
    rows = (
        await session.execute(
            sa.select(
                users.c.id,
                profiles.c.display_name,
                profiles.c.picture_blob_name,
                pending_exists.label("pending_invitation"),
            )
            .join(profiles, profiles.c.user_id == users.c.id)
            .where(_active_friend_condition(user_id), ~already_in_jam)
            .order_by(profiles.c.display_name.asc(), users.c.id.asc())
        )
    ).mappings()
    return [
        JamInvitableFriend(
            user=JamPerson(
                id=item["id"],
                display_name=item["display_name"],
                has_picture=item["picture_blob_name"] is not None,
            ),
            pending_invitation=bool(item["pending_invitation"]),
        )
        for item in rows
    ]


async def _serialize_invitation(
    session: AsyncSession, invitation_id: int, viewer_id: int
) -> DirectJamInvitation:
    inv = (
        (
            await session.execute(
                sa.select(jam_direct_invitation).where(jam_direct_invitation.c.id == invitation_id)
            )
        )
        .mappings()
        .one_or_none()
    )
    if inv is None:
        raise JamDirectInvitationNotFound
    row = await service._jam_row(session, inv["jam_id"])
    if row is None:
        raise JamDirectInvitationNotFound
    (summary,) = await service._summaries(session, viewer_id, [row])
    joined = await service._membership(session, viewer_id, row.id) is not None
    return DirectJamInvitation(
        id=inv["id"],
        jam_id=row.id,
        title=row.title,
        creator=summary.creator,
        participant_count=summary.participant_count,
        expires_at=row.expires_at,
        is_open=summary.is_open,
        already_joined=joined,
        status=inv["status"],
        created_at=inv["created_at"],
    )


async def send_direct_invitation(
    session: AsyncSession, user_id: int, jam_id: int, recipient_id: int
) -> DirectJamInvitation:
    try:
        row = await service._jam_row(session, jam_id, lock="share")
        if row is None or await service._membership(session, user_id, jam_id) is None:
            raise JamNotFound
        if row.creator_id != user_id:
            raise JamActionForbidden
        if not service._is_open(row, datetime.now(UTC)):
            raise JamClosed

        is_friend = await session.scalar(
            sa.select(users.c.id)
            .join(profiles, profiles.c.user_id == users.c.id)
            .where(users.c.id == recipient_id, _active_friend_condition(user_id))
        )
        if is_friend is None:
            raise JamNotFriends

        if await service._membership(session, recipient_id, jam_id) is not None:
            raise JamAlreadyParticipant

        existing_id = await session.scalar(
            sa.select(jam_direct_invitation.c.id).where(
                jam_direct_invitation.c.jam_id == jam_id,
                jam_direct_invitation.c.recipient_id == recipient_id,
                jam_direct_invitation.c.responded_at.is_(None),
            )
        )
        if existing_id is None:
            invitation_id = int(
                await session.scalar(
                    jam_direct_invitation.insert()
                    .values(
                        jam_id=jam_id,
                        inviter_id=user_id,
                        recipient_id=recipient_id,
                        status="pending",
                    )
                    .returning(jam_direct_invitation.c.id)
                )
            )
            await record_notification(
                session, recipient_id, user_id, "jam_invitation", invitation_id, row.title
            )
        else:
            invitation_id = int(existing_id)

        result = await _serialize_invitation(session, invitation_id, recipient_id)
        await session.commit()
        return result
    except BaseException:
        await session.rollback()
        raise


async def list_incoming_invitations(
    session: AsyncSession, user_id: int
) -> list[DirectJamInvitation]:
    now = datetime.now(UTC)
    already_in_jam = sa.exists().where(
        jam_participant.c.jam_id == jam_direct_invitation.c.jam_id,
        jam_participant.c.user_id == user_id,
    )
    ids = (
        await session.scalars(
            sa.select(jam_direct_invitation.c.id)
            .join(jam, jam.c.id == jam_direct_invitation.c.jam_id)
            .where(
                jam_direct_invitation.c.recipient_id == user_id,
                jam_direct_invitation.c.responded_at.is_(None),
                jam.c.ended_at.is_(None),
                jam.c.expires_at > now,
                ~already_in_jam,
            )
            .order_by(jam_direct_invitation.c.id.desc())
        )
    ).all()
    return [await _serialize_invitation(session, int(inv_id), user_id) for inv_id in ids]


async def get_incoming_invitation(
    session: AsyncSession, user_id: int, invitation_id: int
) -> DirectJamInvitation:
    recipient = await session.scalar(
        sa.select(jam_direct_invitation.c.recipient_id).where(
            jam_direct_invitation.c.id == invitation_id
        )
    )
    if recipient != user_id:
        raise JamDirectInvitationNotFound
    return await _serialize_invitation(session, invitation_id, user_id)


async def accept_direct_invitation(
    session: AsyncSession, user_id: int, invitation_id: int
) -> JamDetail:
    try:
        inv = (
            (
                await session.execute(
                    sa.select(jam_direct_invitation)
                    .where(
                        jam_direct_invitation.c.id == invitation_id,
                        jam_direct_invitation.c.recipient_id == user_id,
                    )
                    .with_for_update()
                )
            )
            .mappings()
            .one_or_none()
        )
        if inv is None:
            raise JamDirectInvitationNotFound

        row = await service._jam_row(session, inv["jam_id"], lock="share")
        if row is None:
            raise JamDirectInvitationNotFound

        joined = await service._membership(session, user_id, row.id) is not None
        if not joined:
            if inv["status"] == "declined":
                raise JamDirectInvitationClosed
            await service._require_joinable(session, user_id, row)
            await session.execute(jam_participant.insert().values(jam_id=row.id, user_id=user_id))

        if inv["responded_at"] is None:
            await session.execute(
                jam_direct_invitation.update()
                .where(jam_direct_invitation.c.id == invitation_id)
                .values(status="accepted", responded_at=datetime.now(UTC))
            )

        result = await service._detail(session, user_id, row)
        await session.commit()
        return result
    except BaseException:
        await session.rollback()
        raise


async def decline_direct_invitation(
    session: AsyncSession, user_id: int, invitation_id: int
) -> None:
    try:
        inv = (
            (
                await session.execute(
                    sa.select(jam_direct_invitation)
                    .where(
                        jam_direct_invitation.c.id == invitation_id,
                        jam_direct_invitation.c.recipient_id == user_id,
                    )
                    .with_for_update()
                )
            )
            .mappings()
            .one_or_none()
        )
        if inv is None:
            raise JamDirectInvitationNotFound
        if inv["status"] == "accepted":
            raise JamDirectInvitationClosed
        if inv["responded_at"] is None:
            await session.execute(
                jam_direct_invitation.update()
                .where(jam_direct_invitation.c.id == invitation_id)
                .values(status="declined", responded_at=datetime.now(UTC))
            )
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
