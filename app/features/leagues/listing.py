"""Batched private league cards with the viewer's current-round competition rank."""

from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.leagues.calendar import current_round_bounds
from app.features.leagues.membership import active_membership, participated_in_round
from app.features.leagues.models import league, league_member, league_round, league_score
from app.features.leagues.presentation import picture_url
from app.features.leagues.schemas import LeagueListItem


async def list_leagues(
    session: AsyncSession, user_id: int, *, now: datetime | None = None
) -> list[LeagueListItem]:
    instant = now if now is not None else datetime.now(UTC)
    latest = (
        sa.select(
            league_round.c.id.label("round_id"), league_round.c.start_at, league_round.c.end_at
        )
        .where(league_round.c.league_id == league.c.id, league_round.c.start_at <= instant)
        .order_by(league_round.c.start_at.desc())
        .limit(1)
        .correlate(league)
        .lateral()
    )
    # Aggregate memberships once; never fetch a complete standings payload per card.
    counts = (
        sa.select(league_member.c.league_id, sa.func.count().label("member_count"))
        .where(active_membership())
        .group_by(league_member.c.league_id)
        .subquery()
    )
    rows = (
        (
            await session.execute(
                sa.select(
                    league.c.id,
                    league.c.name,
                    league.c.timezone,
                    league.c.round_frequency,
                    league.c.created_at,
                    league.c.picture_blob_name,
                    league_member.c.role,
                    league_member.c.joined_at,
                    counts.c.member_count,
                    latest.c.round_id,
                    latest.c.start_at,
                    latest.c.end_at,
                )
                .join(league_member, league_member.c.league_id == league.c.id)
                .join(counts, counts.c.league_id == league.c.id)
                .outerjoin(latest, sa.true())
                .where(league_member.c.user_id == user_id, active_membership())
                .order_by(league.c.id)
            )
        )
        .mappings()
        .all()
    )
    valid = [
        row
        for row in rows
        if row.timezone is not None and row.joined_at is not None and row.created_at <= instant
    ]
    positions = {}
    if valid:
        periods = []
        for row in valid:
            if row.end_at is not None and row.end_at > instant:
                periods.append((row.id, row.round_id, row.start_at, row.end_at))
            else:
                start_at, end_at = current_round_bounds(
                    instant, row.end_at or row.created_at, row.timezone, row.round_frequency
                )
                periods.append((row.id, sa.cast(sa.null(), sa.BigInteger), start_at, end_at))
        boundaries = (
            sa.values(
                sa.column("league_id", sa.BigInteger),
                sa.column("round_id", sa.BigInteger),
                sa.column("start_at", sa.DateTime(timezone=True)),
                sa.column("end_at", sa.DateTime(timezone=True)),
            )
            .data(periods)
            .cte("current_round")
        )
        totals = (
            sa.select(
                league_score.c.league_id,
                league_score.c.user_id,
                sa.func.sum(league_score.c.score).label("score"),
            )
            .join(
                boundaries,
                sa.and_(
                    boundaries.c.league_id == league_score.c.league_id,
                    boundaries.c.round_id == league_score.c.round_id,
                ),
            )
            .group_by(league_score.c.league_id, league_score.c.user_id)
            .cte("round_totals")
        )
        ranked = (
            sa.select(
                league_member.c.league_id,
                league_member.c.user_id,
                sa.func.rank()
                .over(
                    partition_by=league_member.c.league_id,
                    order_by=sa.func.coalesce(totals.c.score, 0).desc(),
                )
                .label("position"),
            )
            .join(boundaries, boundaries.c.league_id == league_member.c.league_id)
            .outerjoin(
                totals,
                sa.and_(
                    totals.c.league_id == league_member.c.league_id,
                    totals.c.user_id == league_member.c.user_id,
                ),
            )
            # Match current-round standings: unknown/future incorporation is ineligible.
            .where(participated_in_round(boundaries.c.start_at, boundaries.c.end_at))
            .cte("round_rankings")
        )
        positions = dict(
            (
                await session.execute(
                    sa.select(ranked.c.league_id, ranked.c.position).where(
                        ranked.c.user_id == user_id
                    )
                )
            ).all()
        )
    return [
        LeagueListItem(
            **row,
            picture_url=picture_url(row.id, row.picture_blob_name),
            current_week_position=positions.get(row.id),
        )
        for row in rows
    ]
