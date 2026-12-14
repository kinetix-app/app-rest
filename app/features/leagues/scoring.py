"""Snapshot completed workout inputs and credit each league's daily qualifiers.

Caller holds the account lock and owns the transaction. League locks are acquired
in ascending ID order; round closure uses the same lock.
"""

from datetime import UTC, datetime
from decimal import Decimal

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.accounts.models import Profile
from app.features.leagues.calculation import (
    FORMULA_VERSION,
    elapsed_microseconds,
    local_day,
)
from app.features.leagues.calendar import current_round_bounds, ensure_round
from app.features.leagues.membership import absent_during_workout, active_membership
from app.features.leagues.models import league, league_member, league_round, league_score
from app.features.leagues.result_models import league_result
from app.features.leagues.scoring_rules import (
    FORMULA_VERSIONS,
    LEGACY_SCORING_RULES,
    ScoringFormula,
    ScoringRules,
    score_workout,
)
from app.features.training.models import exercise, exercise_set, session_exercise, training_session


async def credit_completed_session(
    session: AsyncSession, user_id: int, session_id: int, now: datetime | None = None
) -> None:
    """Create one immutable source snapshot and apply each active round's rules."""
    source = (
        (
            await session.execute(
                sa.select(training_session).where(
                    training_session.c.id == session_id,
                    training_session.c.user_id == user_id,
                    training_session.c.ended_at.is_not(None),
                )
            )
        )
        .mappings()
        .one()
    )
    # Formula version, rather than score, marks processed ineligible sessions too.
    if source.league_formula_version is not None:
        return
    volume = await session.scalar(
        sa.select(sa.func.coalesce(sa.func.sum(exercise_set.c.reps * exercise_set.c.weight_kg), 0))
        .select_from(exercise_set.join(session_exercise).join(exercise))
        .where(
            session_exercise.c.session_id == session_id,
            exercise.c.activity_type == "gym",
            exercise_set.c.completed.is_(True),
            exercise_set.c.reps > 0,
            exercise_set.c.weight_kg > 0,
        )
    )
    volume = Decimal(volume)
    weight = await session.scalar(sa.select(Profile.weight_kg).where(Profile.user_id == user_id))
    duration = elapsed_microseconds(source.started_at, source.ended_at)
    inputs = {
        "activity_type": source.activity_type,
        "duration_us": duration,
        "volume_kg_reps": volume,
        "body_weight_kg": weight,
    }
    legacy_score = score_workout(LEGACY_SCORING_RULES, **inputs)
    updated = await session.scalar(
        training_session.update()
        .where(
            training_session.c.id == session_id,
            training_session.c.user_id == user_id,
            training_session.c.league_formula_version.is_(None),
        )
        .values(
            league_score=legacy_score,
            league_volume_kg_reps=volume,
            league_duration_us=duration,
            league_body_weight_kg=weight,
            league_formula_version=FORMULA_VERSION,
        )
        .returning(training_session.c.id)
    )
    if updated is None or source.activity_type != "gym" or duration <= 0:
        return
    leagues = (
        (
            await session.execute(
                sa.select(league)
                .join(league_member, league_member.c.league_id == league.c.id)
                .where(
                    league_member.c.user_id == user_id,
                    league_member.c.joined_at.is_not(None),
                    league_member.c.joined_at <= source.started_at,
                    active_membership(),
                    league.c.timezone.is_not(None),
                )
                .order_by(league.c.id)
                .with_for_update(of=league)
            )
        )
        .mappings()
        .all()
    )
    for league_row in leagues:
        submitted_at = now if now is not None else datetime.now(UTC)
        if not league_row.created_at <= source.started_at <= submitted_at:
            continue
        # Recheck after acquiring the league lock because departure uses the same lock.
        eligible = await session.scalar(
            sa.select(
                sa.exists().where(
                    league_member.c.league_id == league_row.id,
                    league_member.c.user_id == user_id,
                    active_membership(),
                    ~absent_during_workout(
                        league_row.id, user_id, source.started_at, source.ended_at
                    ),
                )
            )
        )
        if not eligible:
            continue
        round_row = await ensure_round(session, league_row, submitted_at)
        if not (round_row.start_at <= source.started_at and source.ended_at < round_row.end_at):
            continue
        rules = ScoringRules.from_columns(round_row)
        score = score_workout(rules, **inputs)
        if score is None:
            continue
        day = local_day(source.started_at, league_row.timezone)
        uses_weight = rules.formula is ScoringFormula.GYM_VOLUME
        values = {
            "league_id": league_row.id,
            "user_id": user_id,
            "local_day": day,
            "round_id": round_row.id,
            "session_id": session_id,
            "score": score,
            "volume_kg_reps": volume if uses_weight else None,
            "duration_us": duration,
            "body_weight_kg": weight if uses_weight else None,
            "ended_at": source.ended_at,
            "formula_version": FORMULA_VERSIONS[rules.formula],
        }
        await session.execute(
            insert(league_score)
            .values(**values)
            .on_conflict_do_nothing(index_elements=["league_id", "session_id"])
        )
        if rules.daily_workout_limit is not None:
            # The league row lock serializes inserts and pruning within a round.
            outside_limit = (
                sa.select(league_score.c.session_id)
                .where(
                    league_score.c.league_id == league_row.id,
                    league_score.c.user_id == user_id,
                    league_score.c.local_day == day,
                    league_score.c.round_id == round_row.id,
                )
                .order_by(
                    league_score.c.score.desc(), league_score.c.ended_at, league_score.c.session_id
                )
                .offset(rules.daily_workout_limit)
            )
            await session.execute(
                league_score.delete().where(
                    league_score.c.league_id == league_row.id,
                    league_score.c.session_id.in_(outside_limit),
                )
            )


async def _session_gym_volume(session: AsyncSession, session_id: int) -> Decimal:
    volume = await session.scalar(
        sa.select(sa.func.coalesce(sa.func.sum(exercise_set.c.reps * exercise_set.c.weight_kg), 0))
        .select_from(exercise_set.join(session_exercise).join(exercise))
        .where(
            session_exercise.c.session_id == session_id,
            exercise.c.activity_type == "gym",
            exercise_set.c.completed.is_(True),
            exercise_set.c.reps > 0,
            exercise_set.c.weight_kg > 0,
        )
    )
    return Decimal(volume)


async def _recompute_open_round_day(
    session: AsyncSession,
    league_row,
    round_row,
    user_id: int,
    member_joined_at: datetime,
    day,
    evaluated_at: datetime,
) -> None:
    """Re-rank all eligible completed gym sessions for one league-local day in an open round."""
    await session.execute(
        league_score.delete().where(
            league_score.c.league_id == league_row.id,
            league_score.c.user_id == user_id,
            league_score.c.round_id == round_row.id,
            league_score.c.local_day == day,
        )
    )
    floor_start = max(round_row.start_at, league_row.created_at, member_joined_at)
    candidates = (
        (
            await session.execute(
                sa.select(training_session).where(
                    training_session.c.user_id == user_id,
                    training_session.c.ended_at.is_not(None),
                    training_session.c.activity_type == "gym",
                    training_session.c.started_at >= floor_start,
                    training_session.c.started_at <= evaluated_at,
                    training_session.c.ended_at < round_row.end_at,
                    training_session.c.league_formula_version.is_not(None),
                    ~absent_during_workout(
                        league_row.id,
                        user_id,
                        training_session.c.started_at,
                        training_session.c.ended_at,
                    ),
                )
            )
        )
        .mappings()
        .all()
    )
    rules = ScoringRules.from_columns(round_row)
    uses_weight = rules.formula is ScoringFormula.GYM_VOLUME
    scored: list[tuple[int, datetime, int, dict]] = []
    for row in candidates:
        if local_day(row.started_at, league_row.timezone) != day:
            continue
        duration = (
            row.league_duration_us
            if row.league_duration_us is not None
            else elapsed_microseconds(row.started_at, row.ended_at)
        )
        volume = Decimal(row.league_volume_kg_reps or 0)
        weight = row.league_body_weight_kg
        score = score_workout(
            rules,
            activity_type=row.activity_type,
            duration_us=duration,
            volume_kg_reps=volume,
            body_weight_kg=weight,
        )
        if score is None:
            continue
        scored.append(
            (
                -score,
                row.ended_at,
                row.id,
                {
                    "league_id": league_row.id,
                    "user_id": user_id,
                    "local_day": day,
                    "round_id": round_row.id,
                    "session_id": row.id,
                    "score": score,
                    "volume_kg_reps": volume if uses_weight else None,
                    "duration_us": duration,
                    "body_weight_kg": weight if uses_weight else None,
                    "ended_at": row.ended_at,
                    "formula_version": FORMULA_VERSIONS[rules.formula],
                },
            )
        )
    scored.sort(key=lambda item: (item[0], item[1], item[2]))
    if rules.daily_workout_limit is not None:
        scored = scored[: rules.daily_workout_limit]
    if scored:
        await session.execute(league_score.insert(), [item[3] for item in scored])


async def recalculate_session_scores(
    session: AsyncSession, user_id: int, session_id: int, now: datetime | None = None
) -> None:
    """Recalculate workout snapshot and open-round league scores; never alter closed rounds."""
    source = (
        (
            await session.execute(
                sa.select(training_session).where(
                    training_session.c.id == session_id,
                    training_session.c.user_id == user_id,
                    training_session.c.ended_at.is_not(None),
                )
            )
        )
        .mappings()
        .one()
    )
    volume = await _session_gym_volume(session, session_id)
    weight = source.league_body_weight_kg
    if weight is None:
        weight = await session.scalar(
            sa.select(Profile.weight_kg).where(Profile.user_id == user_id)
        )
    duration = (
        source.league_duration_us
        if source.league_duration_us is not None
        else elapsed_microseconds(source.started_at, source.ended_at)
    )
    legacy_score = score_workout(
        LEGACY_SCORING_RULES,
        activity_type=source.activity_type,
        duration_us=duration,
        volume_kg_reps=volume,
        body_weight_kg=weight,
    )
    await session.execute(
        training_session.update()
        .where(training_session.c.id == session_id, training_session.c.user_id == user_id)
        .values(
            league_score=legacy_score,
            league_volume_kg_reps=volume,
            league_duration_us=duration,
            league_body_weight_kg=weight,
            league_formula_version=FORMULA_VERSION,
        )
    )
    if source.activity_type != "gym" or duration <= 0:
        return
    leagues = (
        (
            await session.execute(
                sa.select(league, league_member.c.joined_at.label("member_joined_at"))
                .join(league_member, league_member.c.league_id == league.c.id)
                .where(
                    league_member.c.user_id == user_id,
                    league_member.c.joined_at.is_not(None),
                    league_member.c.joined_at <= source.started_at,
                    active_membership(),
                    league.c.timezone.is_not(None),
                )
                .order_by(league.c.id)
                .with_for_update(of=league)
            )
        )
        .mappings()
        .all()
    )
    for league_row in leagues:
        evaluated_at = now if now is not None else datetime.now(UTC)
        if not league_row.created_at <= source.started_at <= evaluated_at:
            continue
        eligible = await session.scalar(
            sa.select(
                sa.exists().where(
                    league_member.c.league_id == league_row.id,
                    league_member.c.user_id == user_id,
                    active_membership(),
                    ~absent_during_workout(
                        league_row.id, user_id, source.started_at, source.ended_at
                    ),
                )
            )
        )
        if not eligible:
            continue
        round_row = await ensure_round(session, league_row, evaluated_at)
        if not (round_row.start_at <= source.started_at and source.ended_at < round_row.end_at):
            continue
        round_closed = await session.scalar(
            sa.select(sa.exists().where(league_result.c.round_id == round_row.id))
        )
        if round_closed:
            continue
        day = local_day(source.started_at, league_row.timezone)
        await _recompute_open_round_day(
            session,
            league_row,
            round_row,
            user_id,
            league_row.member_joined_at,
            day,
            evaluated_at,
        )


async def session_in_closed_round(
    session: AsyncSession,
    user_id: int,
    started_at: datetime,
    ended_at: datetime,
    session_id: int,
    now: datetime | None = None,
) -> bool:
    """Return True when the completed session belongs to at least one closed league round."""
    evaluated_at = now if now is not None else datetime.now(UTC)
    has_closed_score = await session.scalar(
        sa.select(
            sa.exists().where(
                league_score.c.session_id == session_id,
                league_score.c.user_id == user_id,
                league_round.c.id == league_score.c.round_id,
                sa.or_(
                    league_round.c.end_at <= evaluated_at,
                    sa.exists().where(league_result.c.round_id == league_round.c.id),
                ),
            )
        )
    )
    if has_closed_score:
        return True
    leagues = (
        (
            await session.execute(
                sa.select(
                    league.c.id,
                    league.c.created_at,
                    league.c.timezone,
                    league.c.round_frequency,
                )
                .join(league_member, league_member.c.league_id == league.c.id)
                .where(
                    league_member.c.user_id == user_id,
                    league_member.c.joined_at.is_not(None),
                    league_member.c.joined_at <= started_at,
                    active_membership(),
                    league.c.timezone.is_not(None),
                    league.c.created_at <= started_at,
                    ~absent_during_workout(league.c.id, user_id, started_at, ended_at),
                )
            )
        )
        .mappings()
        .all()
    )
    for league_row in leagues:
        if started_at > evaluated_at:
            continue
        latest = (
            (
                await session.execute(
                    sa.select(
                        league_round.c.id,
                        league_round.c.start_at,
                        league_round.c.end_at,
                        sa.exists()
                        .where(league_result.c.round_id == league_round.c.id)
                        .label("has_result"),
                    )
                    .where(
                        league_round.c.league_id == league_row.id,
                        league_round.c.start_at <= evaluated_at,
                    )
                    .order_by(league_round.c.start_at.desc())
                    .limit(1)
                )
            )
            .mappings()
            .one_or_none()
        )
        if latest is not None and latest.end_at > evaluated_at:
            if latest.has_result and latest.start_at <= started_at and ended_at < latest.end_at:
                return True
            active_start = latest.start_at
        else:
            anchor = latest.end_at if latest is not None else league_row.created_at
            active_start, _ = current_round_bounds(
                evaluated_at, anchor, league_row.timezone, league_row.round_frequency
            )
        if started_at < active_start:
            return True
    return False
