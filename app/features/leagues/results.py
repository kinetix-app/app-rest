"""Idempotent lazy closure and monotonic per-member acknowledgement.

A league row lock serializes closure, credit and acknowledgements. Closure saves
the draw with the result, and reading pending results never acknowledges display.
"""

from datetime import UTC, datetime
from secrets import randbelow

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.leagues.calendar import materialize_rounds
from app.features.leagues.errors import LeagueNotFound
from app.features.leagues.membership import eligible_at_close
from app.features.leagues.models import league_member, league_round
from app.features.leagues.penalties import penalties_at
from app.features.leagues.presentation import member_picture_urls
from app.features.leagues.result_models import league_result
from app.features.leagues.standings import lock_league, round_standings


async def close_rounds(session: AsyncSession, row, now: datetime):
    await materialize_rounds(session, row, now)
    rounds = (
        (
            await session.execute(
                sa.select(league_round)
                .where(
                    league_round.c.league_id == row["id"],
                    league_round.c.end_at <= now,
                    ~sa.exists().where(league_result.c.round_id == league_round.c.id),
                )
                .order_by(league_round.c.start_at)
            )
        )
        .mappings()
        .all()
    )
    for period in rounds:
        detail = await round_standings(session, period, 0)
        standings = detail["standings"]
        eligible = set(
            await session.scalars(
                sa.select(league_member.c.user_id).where(
                    league_member.c.league_id == row.id,
                    league_member.c.joined_at < period.end_at,
                    eligible_at_close(row.id, league_member.c.user_id, period.end_at),
                )
            )
        )
        scores = {
            member["user_id"]: int(member["score"])
            for member in standings
            if member["user_id"] in eligible
        }
        minimum = min(scores.values(), default=0)
        losers = (
            [user_id for user_id, score in scores.items() if score == minimum]
            if len(scores) >= 2
            else []
        )
        snapshot = {
            "round_id": period["id"],
            "start_at": period["start_at"].isoformat(),
            "end_at": period["end_at"].isoformat(),
            "standings": standings,
            "loser_user_ids": losers,
        }
        options = await penalties_at(session, row.id, period.start_at) if losers else []
        if options:
            snapshot["penalty_options"] = options
            snapshot["selected_penalty_index"] = randbelow(len(options))
        await session.execute(
            league_result.insert().values(
                league_id=row["id"], round_id=period["id"], snapshot=snapshot
            )
        )


async def pending_results(session: AsyncSession, user_id: int, league_id: int, now=None):
    try:
        row = await lock_league(session, user_id, league_id)
        await close_rounds(session, row, now or datetime.now(UTC))
        member = (
            (
                await session.execute(
                    sa.select(league_member).where(
                        league_member.c.league_id == league_id, league_member.c.user_id == user_id
                    )
                )
            )
            .mappings()
            .one()
        )
        query = (
            (
                sa.select(league_result)
                .join(league_round, league_round.c.id == league_result.c.round_id)
                .where(
                    league_result.c.league_id == league_id,
                    league_round.c.end_at > member["joined_at"],
                    eligible_at_close(league_id, user_id, league_round.c.end_at),
                )
                .order_by(league_result.c.id)
            )
            if member["joined_at"]
            else None
        )
        if query is not None and member["last_seen_result_id"] is not None:
            query = query.where(league_result.c.id > member["last_seen_result_id"])
        result = (
            []
            if query is None
            else [
                {"id": item["id"], **item["snapshot"]}
                for item in (await session.execute(query)).mappings()
            ]
        )
        pictures = await member_picture_urls(session, league_id)
        for item in result:
            item.pop("selected_penalty_index", None)
            item.setdefault("penalty_options", [])
            item["standings"] = [
                {**member, "picture_url": pictures.get(member["user_id"])}
                for member in item["standings"]
            ]
        await session.commit()
        return result
    except Exception:
        await session.rollback()
        raise


async def reveal_penalty(session: AsyncSession, user_id: int, league_id: int, result_id: int):
    async with session.begin():
        await lock_league(session, user_id, league_id)
        snapshot = await session.scalar(
            sa.select(league_result.c.snapshot)
            .join(league_round, league_round.c.id == league_result.c.round_id)
            .join(league_member, league_member.c.league_id == league_result.c.league_id)
            .where(
                league_result.c.id == result_id,
                league_result.c.league_id == league_id,
                league_member.c.user_id == user_id,
                league_member.c.joined_at < league_round.c.end_at,
                eligible_at_close(league_id, user_id, league_round.c.end_at),
            )
        )
        if snapshot is None or "selected_penalty_index" not in snapshot:
            raise LeagueNotFound
        index = snapshot["selected_penalty_index"]
        return {"selected_index": index, "penalty": snapshot["penalty_options"][index]}


async def acknowledge_result(session: AsyncSession, user_id: int, league_id: int, result_id: int):
    try:
        await lock_league(session, user_id, league_id)
        member = (
            (
                await session.execute(
                    sa.select(league_member).where(
                        league_member.c.league_id == league_id, league_member.c.user_id == user_id
                    )
                )
            )
            .mappings()
            .one()
        )
        result = (
            (
                await session.execute(
                    sa.select(league_result)
                    .join(league_round, league_round.c.id == league_result.c.round_id)
                    .where(
                        league_result.c.id == result_id,
                        league_result.c.league_id == league_id,
                        league_round.c.end_at > member["joined_at"],
                        eligible_at_close(league_id, user_id, league_round.c.end_at),
                    )
                )
            )
            .mappings()
            .one_or_none()
            if member["joined_at"]
            else None
        )
        if result is None:
            raise LeagueNotFound
        if member["last_seen_result_id"] is None or result_id > member["last_seen_result_id"]:
            await session.execute(
                league_member.update()
                .where(league_member.c.league_id == league_id, league_member.c.user_id == user_id)
                .values(last_seen_result_id=result_id)
            )
        await session.commit()
    except Exception:
        await session.rollback()
        raise
