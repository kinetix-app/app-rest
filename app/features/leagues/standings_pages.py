"""Bounded standings and credited score history for private leagues."""

from datetime import UTC, date, datetime

import sqlalchemy as sa
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.accounts.models import Profile
from app.features.leagues.calendar import ensure_round, materialize_rounds
from app.features.leagues.errors import LeagueNotFound
from app.features.leagues.membership import participated_in_round
from app.features.leagues.models import league_member, league_round, league_score
from app.features.leagues.presentation import member_picture_url
from app.features.leagues.result_models import league_result
from app.features.leagues.results import close_rounds
from app.features.leagues.scoring_rules import SCORING_RULE_COLUMNS, ScoringFormula, ScoringRules
from app.features.leagues.standings import lock_league
from app.features.leagues.standings_schemas import (
    CalculationInputs,
    ContributionItem,
    ContributionsPage,
    MemberScoreHistory,
    MemberScoreItem,
    RoundCatalog,
    RoundSummary,
    StandingItem,
    StandingsPage,
    StandingsPageQuery,
)

rounds = league_round
daily = league_score
members = league_member


class RoundNotFound(Exception):
    """The requested scoring round is outside this league's available calendar."""


def _extract_losers(snapshot: object) -> list[int]:
    if not isinstance(snapshot, dict):
        return []
    raw_losers = snapshot.get("loser_user_ids", [])
    return [int(user_id) for user_id in raw_losers if isinstance(user_id, int)]


def _compute_losing_streaks(snapshots: list[object]) -> tuple[list[int], dict[int, int]]:
    if not snapshots:
        return [], {}
    last_round_losers = _extract_losers(snapshots[0])
    streaks: dict[int, int] = {}
    for user_id in last_round_losers:
        streak = 0
        for snapshot in snapshots:
            if user_id in _extract_losers(snapshot):
                streak += 1
            else:
                break
        streaks[user_id] = streak
    return last_round_losers, streaks


async def get_round_catalog(session: AsyncSession, viewer_id: int, league_id: int) -> RoundCatalog:
    async with session.begin():
        league = await lock_league(session, viewer_id, league_id)
        now = datetime.now(UTC)
        await close_rounds(session, league, now)
        current = await materialize_rounds(session, league, now)
        rows = (
            await session.execute(
                sa.select(
                    rounds.c.id,
                    rounds.c.start_at,
                    rounds.c.end_at,
                    rounds.c.round_frequency,
                    *(rounds.c[name] for name in SCORING_RULE_COLUMNS),
                )
                .where(rounds.c.league_id == league_id, rounds.c.start_at <= current.start_at)
                .order_by(rounds.c.start_at.desc())
            )
        ).mappings()
        snapshots = list(
            await session.scalars(
                sa.select(league_result.c.snapshot)
                .join(rounds, rounds.c.id == league_result.c.round_id)
                .where(league_result.c.league_id == league_id)
                .order_by(rounds.c.end_at.desc(), league_result.c.id.desc())
            )
        )
        last_round_losers, last_round_loser_streaks = _compute_losing_streaks(snapshots)
        return RoundCatalog(
            timezone=league.timezone,
            current_round_id=current.id,
            rounds=[
                RoundSummary(**row, scoring_rules=ScoringRules.from_columns(row)) for row in rows
            ],
            last_round_loser_user_ids=last_round_losers,
            last_round_loser_streaks=last_round_loser_streaks,
        )


async def _resolve_round(
    session: AsyncSession, league_id: int, round_id: int | None
) -> RowMapping | None:
    if round_id is None:
        return None
    selected_round = (
        (
            await session.execute(
                sa.select(rounds).where(rounds.c.league_id == league_id, rounds.c.id == round_id)
            )
        )
        .mappings()
        .one_or_none()
    )
    if selected_round is None:
        raise RoundNotFound
    return selected_round


async def _resolve_scoring_scope(
    session: AsyncSession, league: RowMapping, query: StandingsPageQuery
) -> tuple[RowMapping | None, ScoringFormula | None]:
    if query.round_id is not None:
        return await _resolve_round(session, league.id, query.round_id), None
    if query.scoring_formula is not None:
        return None, query.scoring_formula
    current = await ensure_round(session, league, datetime.now(UTC))
    return None, ScoringFormula(current.scoring_formula)


def _scoped_scores(
    league_id: int, selected_round: RowMapping | None, scoring_formula: ScoringFormula | None
):
    score_members = members.alias("score_members")
    query = (
        sa.select(
            daily.c.user_id,
            daily.c.local_day,
            daily.c.round_id,
            rounds.c.start_at,
            rounds.c.end_at,
            daily.c.score,
            daily.c.session_id,
            daily.c.ended_at,
        )
        .select_from(daily)
        .join(rounds, rounds.c.id == daily.c.round_id)
        .join(
            score_members,
            sa.and_(
                score_members.c.league_id == daily.c.league_id,
                score_members.c.user_id == daily.c.user_id,
            ),
        )
        .where(daily.c.league_id == league_id, score_members.c.joined_at < rounds.c.end_at)
    )
    if selected_round is not None:
        return query.where(daily.c.round_id == selected_round.id)
    return query.where(rounds.c.scoring_formula == scoring_formula)


def _ranking_page_query(
    league_id: int,
    selected_round: RowMapping | None,
    scoring_formula: ScoringFormula | None,
    offset: int,
    limit: int,
):
    totals_query = (
        _scoped_scores(league_id, selected_round, scoring_formula)
        .with_only_columns(daily.c.user_id, sa.func.sum(daily.c.score).label("score"))
        .group_by(daily.c.user_id)
    )
    candidates = sa.select(members.c.user_id).where(members.c.league_id == league_id)
    if selected_round is not None:
        candidates = candidates.where(
            participated_in_round(selected_round.start_at, selected_round.end_at)
        )
    totals = totals_query.subquery()
    score = sa.func.coalesce(totals.c.score, 0)
    ranked = (
        candidates.add_columns(
            score.label("score"),
            sa.func.rank().over(order_by=score.desc()).label("position"),
        )
        .outerjoin(totals, totals.c.user_id == members.c.user_id)
        .subquery()
    )
    order = (ranked.c.position, ranked.c.user_id)
    page = sa.select(ranked).order_by(*order).offset(offset).limit(limit + 1).subquery()
    return (
        sa.select(page, Profile.display_name, Profile.picture_blob_name, Profile.picture_url)
        .outerjoin(Profile, Profile.user_id == page.c.user_id)
        .order_by(page.c.position, page.c.user_id)
    )


async def get_standings_page(
    session: AsyncSession,
    viewer_id: int,
    league_id: int,
    query: StandingsPageQuery,
) -> StandingsPage:
    async with session.begin():
        league = await lock_league(session, viewer_id, league_id)
        selected_round, formula = await _resolve_scoring_scope(session, league, query)
        offset, limit = query.offset, query.limit
        rows = (
            await session.execute(
                _ranking_page_query(league_id, selected_round, formula, offset, limit)
            )
        ).all()
        return StandingsPage(
            items=[
                StandingItem(
                    user_id=row.user_id,
                    display_name=row.display_name,
                    position=row.position,
                    score=str(int(row.score)),
                    picture_url=member_picture_url(
                        league_id, row.user_id, row.picture_blob_name, row.picture_url
                    ),
                )
                for row in rows[:limit]
            ],
            next_offset=offset + limit if len(rows) > limit else None,
        )


_CALCULATION_COLUMNS = (
    daily.c.volume_kg_reps,
    daily.c.duration_us,
    daily.c.body_weight_kg,
    daily.c.formula_version,
)


def _score_item(row: RowMapping, *, owner: bool) -> MemberScoreItem:
    entry = MemberScoreItem(
        local_day=row.local_day,
        round_id=row.round_id,
        start_at=row.start_at,
        end_at=row.end_at,
        score=str(int(row.score)),
        session_id=row.session_id,
        ended_at=row.ended_at,
    )
    if owner:
        entry.calculation = CalculationInputs.from_score(row)
    return entry


async def get_contributions_page(
    session: AsyncSession,
    viewer_id: int,
    league_id: int,
    query: StandingsPageQuery,
) -> ContributionsPage:
    async with session.begin():
        league = await lock_league(session, viewer_id, league_id)
        selected_round, formula = await _resolve_scoring_scope(session, league, query)
        offset, limit = query.offset, query.limit
        # Only the viewer's private calculation columns are read into the application.
        calculation = [
            sa.case((daily.c.user_id == viewer_id, column)).label(column.key)
            for column in _CALCULATION_COLUMNS
        ]
        page = (
            _scoped_scores(league_id, selected_round, formula)
            .add_columns(*calculation)
            .order_by(daily.c.local_day.desc(), daily.c.user_id, daily.c.session_id)
            .offset(offset)
            .limit(limit + 1)
            .subquery()
        )
        rows = (
            (
                await session.execute(
                    sa.select(
                        page, Profile.display_name, Profile.picture_blob_name, Profile.picture_url
                    )
                    .outerjoin(Profile, Profile.user_id == page.c.user_id)
                    .order_by(page.c.local_day.desc(), page.c.user_id, page.c.session_id)
                )
            )
            .mappings()
            .all()
        )
        return ContributionsPage(
            items=[
                ContributionItem(
                    **_score_item(row, owner=row.user_id == viewer_id).model_dump(
                        exclude_unset=True
                    ),
                    user_id=row.user_id,
                    display_name=row.display_name,
                    picture_url=member_picture_url(
                        league_id, row.user_id, row.picture_blob_name, row.picture_url
                    ),
                )
                for row in rows[:limit]
            ],
            next_offset=offset + limit if len(rows) > limit else None,
        )


async def get_score_history(
    session: AsyncSession,
    viewer_id: int,
    league_id: int,
    member_id: int,
    before: date | None,
    before_session_id: int | None,
    limit: int,
) -> MemberScoreHistory:
    async with session.begin():
        await lock_league(session, viewer_id, league_id)
        target_exists = await session.scalar(
            sa.select(
                sa.exists().where(members.c.league_id == league_id, members.c.user_id == member_id)
            )
        )
        if not target_exists:
            raise LeagueNotFound
        query = (
            sa.select(
                daily.c.local_day,
                daily.c.round_id,
                rounds.c.start_at,
                rounds.c.end_at,
                daily.c.score,
                daily.c.session_id,
                daily.c.ended_at,
            )
            .join(rounds, rounds.c.id == daily.c.round_id)
            .where(daily.c.league_id == league_id, daily.c.user_id == member_id)
        )
        owner = viewer_id == member_id
        if owner:
            query = query.add_columns(*_CALCULATION_COLUMNS)
        if before is not None:
            if before_session_id is None:
                query = query.where(daily.c.local_day < before)
            else:
                query = query.where(
                    sa.tuple_(daily.c.local_day, daily.c.session_id)
                    < sa.tuple_(before, before_session_id)
                )
        rows = (
            (
                await session.execute(
                    query.order_by(daily.c.local_day.desc(), daily.c.session_id.desc()).limit(
                        limit + 1
                    )
                )
            )
            .mappings()
            .all()
        )
        items = [_score_item(row, owner=owner) for row in rows[:limit]]
        cursor = items[-1] if len(rows) > limit else None
        return MemberScoreHistory(
            items=items,
            next_before=cursor.local_day if cursor else None,
            next_before_session_id=cursor.session_id if cursor else None,
        )
