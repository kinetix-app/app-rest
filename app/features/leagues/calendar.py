"""League-local boundaries and persisted round snapshots."""

from datetime import UTC, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.leagues.errors import LegacyLeagueUnavailable
from app.features.leagues.models import league_round
from app.features.leagues.scoring_rules import LEGACY_SCORING_RULES, SCORING_RULE_COLUMNS

RoundFrequency = Literal["weekly", "biweekly", "monthly"]


def weekly_bounds(instant: datetime, timezone: str) -> tuple[datetime, datetime]:
    """Monday inclusive to next Monday exclusive; preserve local DST transitions."""
    zone = ZoneInfo(timezone)
    day = instant.astimezone(zone).date()
    monday = day - timedelta(days=day.weekday())
    return (
        datetime.combine(monday, time.min, zone).astimezone(UTC),
        datetime.combine(monday + timedelta(days=7), time.min, zone).astimezone(UTC),
    )


def round_end(start: datetime, timezone: str, frequency: RoundFrequency) -> datetime:
    if frequency == "weekly":
        return weekly_bounds(start, timezone)[1]

    zone = ZoneInfo(timezone)
    day = start.astimezone(zone).date()
    if frequency == "monthly":
        next_month = (day.replace(day=1) + timedelta(days=31)).replace(day=1)
        return datetime.combine(next_month, time.min, zone).astimezone(UTC)

    monday = day - timedelta(days=day.weekday())
    return datetime.combine(monday + timedelta(days=14), time.min, zone).astimezone(UTC)


def current_round_bounds(
    instant: datetime, start: datetime, timezone: str, frequency: RoundFrequency
) -> tuple[datetime, datetime]:
    """Resolve the bounds of an unmaterialized active round for the league list."""
    end = round_end(start, timezone, frequency)
    while end <= instant:
        start = end
        end = round_end(start, timezone, frequency)
    return start, end


async def materialize_rounds(
    session: AsyncSession, league: RowMapping, instant: datetime
) -> RowMapping:
    """Fill missed periods and preserve existing snapshots under the league row lock."""
    saved_rounds = (
        (
            await session.execute(
                sa.select(league_round)
                .where(league_round.c.league_id == league.id, league_round.c.start_at <= instant)
                .order_by(league_round.c.start_at)
            )
        )
        .mappings()
        .all()
    )
    start = min(league.created_at, saved_rounds[0].start_at) if saved_rounds else league.created_at
    missing = []

    def append_round(end: datetime, settings: dict) -> None:
        nonlocal start
        missing.append(dict(league_id=league.id, start_at=start, end_at=end, **settings))
        start = end

    legacy = {"round_frequency": "weekly", **LEGACY_SCORING_RULES.to_columns()}
    for saved in saved_rounds:
        # Older scoring could write a later week without first materializing missed weeks.
        while start < saved.start_at:
            append_round(min(weekly_bounds(start, league.timezone)[1], saved.start_at), legacy)
        start = saved.end_at

    configured = {name: league[name] for name in ("round_frequency", *SCORING_RULE_COLUMNS)}
    while start <= instant:
        append_round(round_end(start, league.timezone, league.round_frequency), configured)
    if missing:
        await session.execute(league_round.insert(), missing)

    if saved_rounds and saved_rounds[-1].end_at > instant:
        return saved_rounds[-1]
    current = await _saved_round_at(session, league.id, instant)
    if current is None:
        raise LegacyLeagueUnavailable
    return current


async def _saved_round_at(
    session: AsyncSession, league_id: int, instant: datetime
) -> RowMapping | None:
    return (
        (
            await session.execute(
                sa.select(league_round)
                .where(
                    league_round.c.league_id == league_id,
                    league_round.c.start_at <= instant,
                    league_round.c.end_at > instant,
                )
                .order_by(league_round.c.start_at.desc())
                .limit(1)
            )
        )
        .mappings()
        .one_or_none()
    )


async def ensure_round(session: AsyncSession, league: RowMapping, instant: datetime) -> RowMapping:
    """Read or materialize the active snapshot under the league row lock."""
    saved = await _saved_round_at(session, league.id, instant)
    if saved is not None:
        return saved
    return await materialize_rounds(session, league, instant)
