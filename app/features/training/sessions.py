"""Atomic completed aggregates, owned history and deterministic retry recovery."""

import hashlib
import json
from collections.abc import Sequence
from datetime import UTC
from decimal import Decimal

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.accounts.models import User
from app.features.leagues.scoring import (
    credit_completed_session,
    recalculate_session_scores,
    session_in_closed_round,
)
from app.features.training.errors import IdempotencyConflict, InvalidSelection, TrainingNotFound
from app.features.training.models import (
    DEFAULT_SESSION_TITLE,
    exercise,
    exercise_set,
    routine,
    session_draft,
    session_exercise,
    training_session,
)
from app.features.training.schemas import (
    CompletedExercise,
    DraftSnapshot,
    SessionCreate,
    SessionExerciseResponse,
    SessionPage,
    SessionResponse,
    SessionUpdate,
    SetResponse,
    WeightResponse,
)
from app.features.training.service import (
    present_exercises_for_viewer,
    selectable_exercise,
)
from app.features.training.units import WeightUnit, display_weight


def present_set(row, unit: WeightUnit) -> SetResponse:
    result = SetResponse.model_validate(row)
    if result.weight_kg is not None:
        result.weight = WeightResponse(value=display_weight(result.weight_kg, unit), unit=unit)
    return result


def normalized_payload(data: SessionCreate, *, legacy: bool = False) -> dict:
    return {
        "routine_id": data.routine_id,
        "started_at": data.started_at.astimezone(UTC).isoformat(),
        "ended_at": data.ended_at.astimezone(UTC).isoformat(),
        "exercises": [
            {
                "exercise_id": item.exercise_id,
                **({"routine_exercise_id": item.routine_exercise_id} if legacy else {}),
                "sets": [
                    {
                        "reps": value.reps,
                        "weight_kg": str(value.canonical_kg())
                        if value.canonical_kg() is not None
                        else None,
                        **(
                            {
                                "duration_seconds": value.duration_seconds,
                                "distance_km": str(value.distance_km),
                            }
                            if value.duration_seconds is not None
                            else {}
                        ),
                    }
                    for value in item.sets
                ],
            }
            for item in data.exercises
        ],
    }


async def get_session(
    session: AsyncSession, user_id: int, session_id: int, unit: WeightUnit = "kg"
) -> SessionResponse:
    row = (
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
        .first()
    )
    if row is None:
        raise TrainingNotFound
    entries = (
        (
            await session.execute(
                sa.select(session_exercise)
                .where(session_exercise.c.session_id == session_id)
                .order_by(session_exercise.c.exercise_order, session_exercise.c.id)
            )
        )
        .mappings()
        .all()
    )
    # Historical visibility derives from the owned workout; catalogue visibility can change.
    exercise_rows = (
        (
            await session.execute(
                sa.select(exercise).where(
                    exercise.c.id.in_([entry["exercise_id"] for entry in entries])
                )
            )
        )
        .mappings()
        .all()
    )
    exercises = await present_exercises_for_viewer(session, exercise_rows, user_id)
    sets = {}
    total_reps = 0
    total_volume_kg = Decimal(0)
    for value in (
        await session.execute(
            sa.select(exercise_set)
            .where(exercise_set.c.session_exercise_id.in_([entry["id"] for entry in entries]))
            .order_by(exercise_set.c.set_number, exercise_set.c.id)
        )
    ).mappings():
        recorded = present_set(value, unit)
        sets.setdefault(value["session_exercise_id"], []).append(recorded)
        reps = recorded.reps or 0
        total_reps += reps
        total_volume_kg += (recorded.weight_kg or 0) * reps
    closed_round = await session_in_closed_round(
        session, user_id, row["started_at"], row["ended_at"], session_id
    )
    return SessionResponse(
        **{
            key: row[key]
            for key in (
                "id",
                "client_session_id",
                "routine_id",
                "title",
                "activity_type",
                "started_at",
                "ended_at",
            )
        },
        total_reps=total_reps,
        total_volume_kg=display_weight(total_volume_kg, "kg"),
        has_closed_league_round=closed_round,
        exercises=[
            SessionExerciseResponse(
                id=entry["id"],
                exercise_order=entry["exercise_order"],
                exercise=exercises[entry["exercise_id"]],
                sets=sets.get(entry["id"], []),
            )
            for entry in entries
        ],
    )


async def list_sessions(
    session: AsyncSession, user_id: int, limit: int, offset: int, unit: WeightUnit = "kg"
) -> SessionPage:
    ids = list(
        await session.scalars(
            sa.select(training_session.c.id)
            .where(training_session.c.user_id == user_id, training_session.c.ended_at.is_not(None))
            .order_by(training_session.c.ended_at.desc(), training_session.c.id.desc())
            .limit(limit)
            .offset(offset)
        )
    )
    return SessionPage(
        items=[await get_session(session, user_id, value, unit) for value in ids],
        limit=limit,
        offset=offset,
    )


async def validate_sources(
    session: AsyncSession, user_id: int, data: SessionCreate | DraftSnapshot
) -> str:
    title = DEFAULT_SESSION_TITLE
    if data.routine_id is not None:
        name = await session.scalar(
            sa.select(routine.c.name)
            .where(
                routine.c.id == data.routine_id,
                routine.c.user_id == user_id,
                routine.c.deleted_at.is_(None),
            )
            .with_for_update(read=True)
        )
        if name is None:
            raise InvalidSelection
        title = name.strip() or DEFAULT_SESSION_TITLE
    requested = {item.exercise_id for item in data.exercises}
    available = dict(
        (
            await session.execute(
                sa.select(exercise.c.id, exercise.c.activity_type).where(
                    exercise.c.id.in_(requested), selectable_exercise(user_id)
                )
            )
        ).all()
    )
    if requested != set(available):
        raise InvalidSelection
    for item in data.exercises:
        for value in item.sets:
            try:
                value.validate_activity(
                    available[item.exercise_id],
                    incomplete=hasattr(value, "completed") and not value.completed,
                )
            except ValueError:
                raise InvalidSelection from None
    return title


def _accepted_session_fingerprints(data: SessionCreate) -> set[str]:
    payloads = (normalized_payload(data), normalized_payload(data, legacy=True))
    return {
        hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        for payload in payloads
    }


async def _lock_user_without_active_draft(
    session: AsyncSession, user_id: int, client_session_id
) -> None:
    await session.execute(sa.select(User.id).where(User.id == user_id).with_for_update())
    active_draft = await session.scalar(
        sa.select(session_draft.c.id).where(
            session_draft.c.user_id == user_id,
            session_draft.c.client_session_id == client_session_id,
            session_draft.c.completed_session_id.is_(None),
        )
    )
    if active_draft:
        raise IdempotencyConflict


async def _find_session_by_client_id(session: AsyncSession, user_id: int, client_session_id):
    result = await session.execute(
        sa.select(training_session.c.id, training_session.c.payload_fingerprint).where(
            training_session.c.user_id == user_id,
            training_session.c.client_session_id == client_session_id,
        )
    )
    return result.mappings().first()


async def _completed_retry(
    session: AsyncSession,
    user_id: int,
    existing,
    accepted_fingerprints: set[str],
    unit: WeightUnit,
) -> SessionResponse:
    if existing["payload_fingerprint"] not in accepted_fingerprints:
        raise IdempotencyConflict
    return await get_session(session, user_id, existing["id"], unit)


async def _insert_session(
    session: AsyncSession, user_id: int, data: SessionCreate, fingerprint: str, title: str
) -> int | None:
    return await session.scalar(
        insert(training_session)
        .values(
            user_id=user_id,
            routine_id=data.routine_id,
            title=title,
            activity_type="gym",
            client_session_id=data.client_session_id,
            payload_fingerprint=fingerprint,
            started_at=data.started_at,
            ended_at=data.ended_at,
        )
        .on_conflict_do_nothing(
            index_elements=[training_session.c.user_id, training_session.c.client_session_id]
        )
        .returning(training_session.c.id)
    )


async def _insert_session_exercises(
    session: AsyncSession, session_id: int, exercises: Sequence[CompletedExercise]
) -> None:
    for position, item in enumerate(exercises, 1):
        entry_id = await session.scalar(
            session_exercise.insert()
            .values(
                session_id=session_id,
                exercise_id=item.exercise_id,
                exercise_order=position,
            )
            .returning(session_exercise.c.id)
        )
        if item.sets:
            await session.execute(
                exercise_set.insert(),
                [
                    {
                        "session_exercise_id": entry_id,
                        "set_number": number,
                        "reps": value.reps,
                        "weight_kg": value.canonical_kg(),
                        "duration_seconds": value.duration_seconds,
                        "distance_km": value.distance_km,
                        "completed": True,
                    }
                    for number, value in enumerate(item.sets, 1)
                ],
            )


async def _concurrent_session_id(
    session: AsyncSession,
    user_id: int,
    data: SessionCreate,
    accepted_fingerprints: set[str],
) -> int:
    result = await session.execute(
        sa.select(training_session.c.id, training_session.c.payload_fingerprint).where(
            training_session.c.user_id == user_id,
            training_session.c.client_session_id == data.client_session_id,
        )
    )
    existing = result.mappings().one()
    if existing["payload_fingerprint"] not in accepted_fingerprints:
        raise IdempotencyConflict
    return existing["id"]


async def create_session(
    session: AsyncSession,
    user_id: int,
    data: SessionCreate,
    unit: WeightUnit = "kg",
    *,
    commit: bool = True,
) -> tuple[SessionResponse, bool]:
    accepted_fingerprints = _accepted_session_fingerprints(data)
    fingerprint = hashlib.sha256(
        json.dumps(normalized_payload(data), sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    try:
        if commit:
            # Legacy submission cannot bypass an active snapshot's finish transition.
            await _lock_user_without_active_draft(session, user_id, data.client_session_id)
        # Check the key first: retries remain valid even after source templates/catalogue change.
        existing = await _find_session_by_client_id(session, user_id, data.client_session_id)
        if existing is not None:
            result = await _completed_retry(session, user_id, existing, accepted_fingerprints, unit)
            if commit:
                await session.commit()
            return result, False
        title = await validate_sources(session, user_id, data)
        identifier = await _insert_session(session, user_id, data, fingerprint, title)
        created = identifier is not None
        if identifier is None:
            identifier = await _concurrent_session_id(session, user_id, data, accepted_fingerprints)
        else:
            await _insert_session_exercises(session, identifier, data.exercises)
            await credit_completed_session(session, user_id, identifier)
        result = await get_session(session, user_id, identifier, unit)
        if commit:
            await session.commit()
        return result, created
    except Exception:
        await session.rollback()
        raise


async def _validate_update_exercises(
    session: AsyncSession,
    user_id: int,
    existing_exercise_ids: set[int],
    exercises: Sequence[CompletedExercise],
) -> None:
    requested = {item.exercise_id for item in exercises}
    visibility = (
        sa.or_(exercise.c.id.in_(existing_exercise_ids), selectable_exercise(user_id))
        if existing_exercise_ids
        else selectable_exercise(user_id)
    )
    available = dict(
        (
            await session.execute(
                sa.select(exercise.c.id, exercise.c.activity_type).where(
                    exercise.c.id.in_(requested), visibility
                )
            )
        ).all()
    )
    if requested != set(available):
        raise InvalidSelection
    for item in exercises:
        for value in item.sets:
            try:
                value.validate_activity(available[item.exercise_id], incomplete=False)
            except ValueError:
                raise InvalidSelection from None


async def update_session(
    session: AsyncSession,
    user_id: int,
    session_id: int,
    data: SessionUpdate,
    unit: WeightUnit = "kg",
) -> SessionResponse:
    """Edit a completed workout in place without changing elapsed time or closed league rounds."""
    try:
        await session.execute(sa.select(User.id).where(User.id == user_id).with_for_update())
        existing_id = await session.scalar(
            sa.select(training_session.c.id)
            .where(
                training_session.c.id == session_id,
                training_session.c.user_id == user_id,
                training_session.c.ended_at.is_not(None),
            )
            .with_for_update()
        )
        if existing_id is None:
            raise TrainingNotFound
        if data.exercises is not None:
            existing_rows = (
                await session.execute(
                    sa.select(session_exercise.c.id, session_exercise.c.exercise_id).where(
                        session_exercise.c.session_id == session_id
                    )
                )
            ).all()
            existing_slot_ids = [row.id for row in existing_rows]
            existing_exercise_ids = {row.exercise_id for row in existing_rows}
            await _validate_update_exercises(
                session, user_id, existing_exercise_ids, data.exercises
            )
            if existing_slot_ids:
                await session.execute(
                    sa.delete(exercise_set).where(
                        exercise_set.c.session_exercise_id.in_(existing_slot_ids)
                    )
                )
            await session.execute(
                sa.delete(session_exercise).where(session_exercise.c.session_id == session_id)
            )
            await _insert_session_exercises(session, session_id, data.exercises)
        if data.title is not None:
            await session.execute(
                training_session.update()
                .where(training_session.c.id == session_id)
                .values(title=data.title)
            )
        if data.exercises is not None:
            await recalculate_session_scores(session, user_id, session_id)
        result = await get_session(session, user_id, session_id, unit)
        await session.commit()
        return result
    except Exception:
        await session.rollback()
        raise
