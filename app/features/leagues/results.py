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
from app.features.leagues.models import league, league_member, league_round
from app.features.leagues.penalties import penalties_at
from app.features.leagues.presentation import member_picture_urls
from app.features.leagues.result_models import league_result
from app.features.leagues.standings import lock_league, round_standings
from app.features.notifications.friend_push import deliver_queued_push_events
from app.features.notifications.inbox import record_notification
from app.features.posts.models import post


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
        result_id = await session.scalar(
            league_result.insert()
            .values(league_id=row["id"], round_id=period["id"], snapshot=snapshot)
            .returning(league_result.c.id)
        )
        for member_id in sorted(eligible):
            await record_notification(
                session, int(member_id), None, "league_round_result", int(result_id), row["name"]
            )
            if options and member_id in losers:
                await record_notification(
                    session, int(member_id), None, "league_penalty", int(result_id), row["name"]
                )


async def read_saved_result(session: AsyncSession, user_id: int, result_id: int, *, penalty: bool):
    result = (
        await session.execute(
            sa.select(league_result.c.league_id, league_result.c.snapshot)
            .join(league_round, league_round.c.id == league_result.c.round_id)
            .join(league_member, league_member.c.league_id == league_result.c.league_id)
            .where(
                league_result.c.id == result_id,
                league_member.c.user_id == user_id,
                league_member.c.joined_at < league_round.c.end_at,
                eligible_at_close(league_result.c.league_id, user_id, league_round.c.end_at),
            )
        )
    ).one_or_none()
    if result is None:
        raise LeagueNotFound
    league_row = await lock_league(session, user_id, result.league_id)
    snapshot = result.snapshot
    assignment = None
    if penalty:
        index = snapshot.get("selected_penalty_index")
        if user_id not in snapshot["loser_user_ids"] or index is None:
            raise LeagueNotFound
        assignment = snapshot["penalty_options"][index]
    return {
        "league_name": league_row.name,
        "start_at": snapshot["start_at"],
        "end_at": snapshot["end_at"],
        "standings": snapshot["standings"],
        "penalty": assignment,
    }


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


async def list_shareable_results(
    session: AsyncSession, user_id: int, league_id: int, now=None
) -> list[dict]:
    """Return closed round results eligible for the viewer without spoiling unacknowledged draws."""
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
        if not member["joined_at"]:
            await session.commit()
            return []
        rows = (
            (
                await session.execute(
                    sa.select(
                        league_result.c.id,
                        league_result.c.round_id,
                        league_result.c.snapshot,
                        league_round.c.start_at,
                        league_round.c.end_at,
                        sa.exists()
                        .where(
                            post.c.user_id == user_id,
                            post.c.league_result_id == league_result.c.id,
                        )
                        .label("already_shared"),
                    )
                    .join(league_round, league_round.c.id == league_result.c.round_id)
                    .where(
                        league_result.c.league_id == league_id,
                        league_round.c.end_at > member["joined_at"],
                        eligible_at_close(league_id, user_id, league_round.c.end_at),
                    )
                    .order_by(league_round.c.end_at.desc(), league_result.c.id.desc())
                )
            )
            .mappings()
            .all()
        )
        last_seen = member["last_seen_result_id"]
        items: list[dict] = []
        for item in rows:
            snapshot = item["snapshot"]
            standings = snapshot.get("standings", [])
            losers = {
                int(uid) for uid in snapshot.get("loser_user_ids", []) if isinstance(uid, int)
            }
            author_entry = next(
                (entry for entry in standings if entry.get("user_id") == user_id), None
            )
            options = snapshot.get("penalty_options") or []
            idx = snapshot.get("selected_penalty_index")
            has_penalty = isinstance(idx, int) and 0 <= idx < len(options)
            revealed = last_seen is not None and item["id"] <= last_seen
            items.append(
                {
                    "result_id": item["id"],
                    "round_id": item["round_id"],
                    "start_at": item["start_at"],
                    "end_at": item["end_at"],
                    "author_score": str(author_entry["score"]) if author_entry else None,
                    "author_position": int(author_entry["position"]) if author_entry else None,
                    "author_is_loser": user_id in losers,
                    "has_penalty": has_penalty,
                    "selected_penalty": str(options[idx]) if (has_penalty and revealed) else None,
                    "already_shared": bool(item["already_shared"]),
                }
            )
        await session.commit()
        return items
    except Exception:
        await session.rollback()
        raise


async def close_due_rounds_once(session_factory, push_sender, now: datetime | None = None) -> None:
    """Materialize and close any elapsed league rounds so notifications deliver proactively."""
    current = now or datetime.now(UTC)
    async with session_factory() as read_session:
        league_ids = (
            await read_session.scalars(
                sa.select(league.c.id).where(league.c.timezone.is_not(None)).order_by(league.c.id)
            )
        ).all()

    for league_id in league_ids:
        events: list[tuple[int, int | None, str, int, str]] = []
        async with session_factory() as session:
            try:
                row = (
                    (
                        await session.execute(
                            sa.select(league)
                            .where(league.c.id == league_id)
                            .with_for_update(skip_locked=True)
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if row is None:
                    await session.rollback()
                    continue
                await close_rounds(session, row, current)
                events = session.info.pop("friend_push_events", [])
                await session.commit()
            except Exception:
                await session.rollback()
                continue
        if events:
            await deliver_queued_push_events(events, session_factory, push_sender)
