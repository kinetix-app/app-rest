"""League deletion and membership departure under the league row lock."""

from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.storage.azure import BlobStorage
from app.features.leagues.errors import LastLeagueAdmin, LeagueNotFound
from app.features.leagues.membership import active_membership
from app.features.leagues.models import (
    league,
    league_direct_invitation,
    league_invitation,
    league_member,
    league_membership_absence,
    league_penalty_pool,
    league_round,
    league_score,
)
from app.features.leagues.pictures import cleanup_league_picture
from app.features.leagues.result_models import league_result
from app.features.leagues.service import require_league_admin
from app.features.posts.models import post


async def leave_league(session: AsyncSession, user_id: int, league_id: int) -> None:
    async with session.begin():
        membership = (
            await session.execute(
                sa.select(league.c.created_by, league_member.c.role)
                .select_from(league)
                .join(league_member, league_member.c.league_id == league.c.id)
                .where(league.c.id == league_id, league_member.c.user_id == user_id)
                .with_for_update(of=league)
            )
        ).one_or_none()
        if membership is None:
            raise LeagueNotFound
        own_membership = (
            league_member.c.league_id == league_id,
            league_member.c.user_id == user_id,
        )
        if not await session.scalar(
            sa.select(sa.exists().where(*own_membership, active_membership()))
        ):
            return
        if membership.role == "admin":
            other_admin = await session.scalar(
                sa.select(
                    sa.exists().where(
                        league_member.c.league_id == league_id,
                        league_member.c.user_id != user_id,
                        league_member.c.role == "admin",
                        active_membership(),
                    )
                )
            )
            if not other_admin:
                raise LastLeagueAdmin
            if membership.created_by != user_id:
                await session.execute(
                    league_member.update().where(*own_membership).values(role="member")
                )
        await session.execute(
            league_membership_absence.insert().values(
                league_id=league_id, user_id=user_id, left_at=datetime.now(UTC)
            )
        )


async def delete_league(
    session: AsyncSession, user_id: int, league_id: int, storage: BlobStorage | None
) -> None:
    async with session.begin():
        row = await require_league_admin(session, user_id, league_id, lock=True)
        # Clear references to results and league before removing dependent rows.
        await session.execute(
            post.update()
            .where(post.c.league_id == league_id)
            .values(league_id=None, league_result_id=None)
        )
        await session.execute(
            league_member.update()
            .where(league_member.c.league_id == league_id)
            .values(last_seen_result_id=None)
        )
        for table in (
            league_direct_invitation,
            league_invitation,
            league_penalty_pool,
            league_membership_absence,
            league_score,
            league_result,
            league_round,
            league_member,
        ):
            await session.execute(table.delete().where(table.c.league_id == league_id))
        await session.execute(league.delete().where(league.c.id == league_id))
    await cleanup_league_picture(storage, row.picture_blob_name, league_id)
