"""Direct friend-only invitations to join a private league."""

from datetime import UTC, datetime, timedelta
from typing import Literal

import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.accounts.models import Profile, User
from app.features.leagues import service
from app.features.leagues.membership import active_membership
from app.features.leagues.models import (
    league,
    league_direct_invitation,
    league_member,
    league_membership_absence,
)
from app.features.leagues.schemas import LeagueDetail
from app.features.notifications.inbox import record_notification
from app.features.social.schemas import Person
from app.features.social.service import friend_ids_query

users = User.__table__
profiles = Profile.__table__

DirectInvitationStatus = Literal["pending", "accepted", "declined", "expired"]
DIRECT_INVITATION_TTL = timedelta(hours=48)


class DirectInvitationNotFound(Exception):
    pass


class DirectInvitationNotFriends(Exception):
    pass


class DirectInvitationAlreadyMember(Exception):
    pass


class DirectInvitationClosed(Exception):
    pass


class InvitableFriend(BaseModel):
    user: Person
    pending_invitation: bool


class DirectInvitationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: int = Field(strict=True, gt=0, le=2**63 - 1)


class DirectLeagueInvitation(BaseModel):
    id: int
    league_id: int
    league_name: str
    description: str | None
    member_count: int
    inviter: Person
    recipient_id: int
    status: DirectInvitationStatus
    already_member: bool
    created_at: datetime


def _active_friend_condition(caller_id: int):
    return sa.and_(
        users.c.status == "active",
        profiles.c.display_name.is_not(None),
        users.c.id.in_(friend_ids_query(caller_id)),
    )


def _active_league_member_exists(league_id_col, user_id_col):
    return sa.exists().where(
        league_member.c.league_id == league_id_col,
        league_member.c.user_id == user_id_col,
        active_membership(),
    )


async def list_invitable_friends(
    session: AsyncSession, user_id: int, league_id: int
) -> list[InvitableFriend]:
    await service.require_league_admin(session, user_id, league_id)
    pending_exists = sa.exists().where(
        league_direct_invitation.c.league_id == league_id,
        league_direct_invitation.c.recipient_id == users.c.id,
        league_direct_invitation.c.responded_at.is_(None),
        league_direct_invitation.c.created_at > datetime.now(UTC) - DIRECT_INVITATION_TTL,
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
            .where(
                _active_friend_condition(user_id),
                ~_active_league_member_exists(league_id, users.c.id),
            )
            .order_by(profiles.c.display_name.asc(), users.c.id.asc())
        )
    ).mappings()
    return [
        InvitableFriend(
            user=Person(
                id=row["id"],
                display_name=row["display_name"],
                has_picture=row["picture_blob_name"] is not None,
            ),
            pending_invitation=bool(row["pending_invitation"]),
        )
        for row in rows
    ]


async def _serialize_invitation(
    session: AsyncSession, invitation_id: int, viewer_id: int
) -> DirectLeagueInvitation:
    inviter_profile = profiles.alias("inviter_profile")
    member_count_subq = (
        sa.select(sa.func.count())
        .select_from(league_member)
        .where(
            league_member.c.league_id == league_direct_invitation.c.league_id,
            active_membership(),
        )
        .correlate(league_direct_invitation)
        .scalar_subquery()
    )
    already_member_subq = _active_league_member_exists(
        league_direct_invitation.c.league_id, viewer_id
    )
    row = (
        (
            await session.execute(
                sa.select(
                    league_direct_invitation.c.id,
                    league_direct_invitation.c.league_id,
                    league_direct_invitation.c.inviter_id,
                    league_direct_invitation.c.recipient_id,
                    league_direct_invitation.c.status,
                    league_direct_invitation.c.created_at,
                    league.c.name.label("league_name"),
                    league.c.description,
                    inviter_profile.c.display_name.label("inviter_name"),
                    inviter_profile.c.picture_blob_name.label("inviter_picture"),
                    member_count_subq.label("member_count"),
                    already_member_subq.label("already_member"),
                )
                .join(league, league.c.id == league_direct_invitation.c.league_id)
                .outerjoin(
                    inviter_profile,
                    inviter_profile.c.user_id == league_direct_invitation.c.inviter_id,
                )
                .where(league_direct_invitation.c.id == invitation_id)
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise DirectInvitationNotFound
    return DirectLeagueInvitation(
        id=row["id"],
        league_id=row["league_id"],
        league_name=row["league_name"],
        description=row["description"],
        member_count=int(row["member_count"] or 0),
        inviter=Person(
            id=row["inviter_id"],
            display_name=row["inviter_name"],
            has_picture=row["inviter_picture"] is not None,
        ),
        recipient_id=row["recipient_id"],
        status=(
            "expired"
            if row["status"] == "pending"
            and row["created_at"] <= datetime.now(UTC) - DIRECT_INVITATION_TTL
            else row["status"]
        ),
        already_member=bool(row["already_member"]),
        created_at=row["created_at"],
    )


async def send_direct_invitation(
    session: AsyncSession, user_id: int, league_id: int, recipient_id: int
) -> DirectLeagueInvitation:
    try:
        await service.require_league_admin(session, user_id, league_id, lock=True)
        is_friend = await session.scalar(
            sa.select(users.c.id)
            .join(profiles, profiles.c.user_id == users.c.id)
            .where(users.c.id == recipient_id, _active_friend_condition(user_id))
        )
        if is_friend is None:
            raise DirectInvitationNotFriends
        already_member = await session.scalar(
            sa.select(_active_league_member_exists(league_id, recipient_id))
        )
        if already_member:
            raise DirectInvitationAlreadyMember

        now = datetime.now(UTC)
        await session.execute(
            league_direct_invitation.update()
            .where(
                league_direct_invitation.c.league_id == league_id,
                league_direct_invitation.c.recipient_id == recipient_id,
                league_direct_invitation.c.responded_at.is_(None),
                league_direct_invitation.c.created_at <= now - DIRECT_INVITATION_TTL,
            )
            .values(responded_at=now)
        )
        existing_id = await session.scalar(
            sa.select(league_direct_invitation.c.id).where(
                league_direct_invitation.c.league_id == league_id,
                league_direct_invitation.c.recipient_id == recipient_id,
                league_direct_invitation.c.responded_at.is_(None),
            )
        )
        if existing_id is None:
            invitation_id = int(
                await session.scalar(
                    league_direct_invitation.insert()
                    .values(
                        league_id=league_id,
                        inviter_id=user_id,
                        recipient_id=recipient_id,
                        status="pending",
                    )
                    .returning(league_direct_invitation.c.id)
                )
            )
            await record_notification(
                session, recipient_id, user_id, "league_invitation", invitation_id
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
) -> list[DirectLeagueInvitation]:
    ids = (
        await session.scalars(
            sa.select(league_direct_invitation.c.id)
            .where(
                league_direct_invitation.c.recipient_id == user_id,
                league_direct_invitation.c.responded_at.is_(None),
                league_direct_invitation.c.created_at > datetime.now(UTC) - DIRECT_INVITATION_TTL,
                ~_active_league_member_exists(league_direct_invitation.c.league_id, user_id),
            )
            .order_by(league_direct_invitation.c.id.desc())
        )
    ).all()
    return [await _serialize_invitation(session, int(inv_id), user_id) for inv_id in ids]


async def get_incoming_invitation(
    session: AsyncSession, user_id: int, invitation_id: int
) -> DirectLeagueInvitation:
    recipient = await session.scalar(
        sa.select(league_direct_invitation.c.recipient_id).where(
            league_direct_invitation.c.id == invitation_id
        )
    )
    if recipient != user_id:
        raise DirectInvitationNotFound
    return await _serialize_invitation(session, invitation_id, user_id)


async def accept_direct_invitation(
    session: AsyncSession, user_id: int, invitation_id: int
) -> LeagueDetail:
    try:
        locked = await session.scalar(
            sa.select(league.c.id)
            .join(league_direct_invitation, league_direct_invitation.c.league_id == league.c.id)
            .where(
                league_direct_invitation.c.id == invitation_id,
                league_direct_invitation.c.recipient_id == user_id,
            )
            .with_for_update(of=league)
        )
        if locked is None:
            raise DirectInvitationNotFound
        inv = (
            (
                await session.execute(
                    sa.select(league_direct_invitation)
                    .where(
                        league_direct_invitation.c.id == invitation_id,
                        league_direct_invitation.c.recipient_id == user_id,
                    )
                    .with_for_update()
                )
            )
            .mappings()
            .one_or_none()
        )
        if inv is None:
            raise DirectInvitationNotFound

        already_member = await session.scalar(
            sa.select(_active_league_member_exists(inv["league_id"], user_id))
        )
        if not already_member and (
            inv["status"] != "pending"
            or inv["created_at"] <= datetime.now(UTC) - DIRECT_INVITATION_TTL
        ):
            raise DirectInvitationClosed

        now = datetime.now(UTC)
        await session.execute(
            insert(league_member)
            .values(
                league_id=inv["league_id"],
                user_id=user_id,
                role="member",
                joined_at=now,
            )
            .on_conflict_do_nothing(index_elements=["user_id", "league_id"])
        )
        await session.execute(
            league_membership_absence.update()
            .where(
                league_membership_absence.c.league_id == inv["league_id"],
                league_membership_absence.c.user_id == user_id,
                league_membership_absence.c.rejoined_at.is_(None),
            )
            .values(rejoined_at=now)
        )
        if inv["responded_at"] is None:
            await session.execute(
                league_direct_invitation.update()
                .where(league_direct_invitation.c.id == invitation_id)
                .values(status="accepted", responded_at=now)
            )
            await record_notification(
                session, inv["inviter_id"], user_id, "league_accepted", inv["league_id"]
            )

        result = await service.get_league(session, user_id, inv["league_id"])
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
                    sa.select(league_direct_invitation)
                    .where(
                        league_direct_invitation.c.id == invitation_id,
                        league_direct_invitation.c.recipient_id == user_id,
                    )
                    .with_for_update()
                )
            )
            .mappings()
            .one_or_none()
        )
        if inv is None:
            raise DirectInvitationNotFound
        if inv["status"] == "accepted":
            raise DirectInvitationClosed
        if inv["responded_at"] is None:
            await session.execute(
                league_direct_invitation.update()
                .where(league_direct_invitation.c.id == invitation_id)
                .values(status="declined", responded_at=datetime.now(UTC))
            )
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
