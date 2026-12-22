"""Owned routine transactions and catalogue queries."""

import re
from collections.abc import Mapping, Sequence
from typing import Any, Literal

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.features.accounts.models import Profile
from app.features.accounts.pictures import blob_revision
from app.features.posts.models import post
from app.features.posts.visibility import visible_posts
from app.features.training.errors import InvalidSelection, TrainingNotFound
from app.features.training.history import last_configurations
from app.features.training.models import (
    exercise,
    exercise_bookmark,
    routine,
    routine_exercise,
    routine_exercise_set,
    saved_custom_exercise,
    session_exercise,
    training_session,
)
from app.features.training.schemas import (
    BodyPartList,
    ExerciseBookmarkResponse,
    ExerciseConfiguration,
    ExerciseCreator,
    ExercisePage,
    ExerciseResponse,
    ExerciseSelection,
    ExerciseSummary,
    MuscleGroupList,
    PlannedSet,
    RoutineCreate,
    RoutineExerciseResponse,
    RoutinePage,
    RoutinePatch,
    RoutineResponse,
    RoutineSummary,
    SessionResponse,
    SetResponse,
    WeightResponse,
)
from app.features.training.units import WeightUnit, display_weight


def selectable_exercise(user_id: int) -> ColumnElement[bool]:
    # Nullable ownership is not publication. Only the explicit seed's global
    # catalogue, the current account's active exercises, and saved custom
    # exercises from other users are selectable.
    is_saved = sa.exists(
        sa.select(1).where(
            saved_custom_exercise.c.user_id == user_id,
            saved_custom_exercise.c.exercise_id == exercise.c.id,
        )
    )
    return sa.and_(
        exercise.c.deleted_at.is_(None),
        exercise.c.activity_type.in_(("gym", "cardio")),
        sa.or_(
            exercise.c.user_id == user_id,
            is_saved,
            sa.and_(
                exercise.c.user_id.is_(None),
                exercise.c.source == "ascend_edb_v2",
                exercise.c.external_id.is_not(None),
                exercise.c.imported_at.is_not(None),
            ),
        ),
    )


def accessible_exercise(user_id: int) -> ColumnElement[bool]:
    """Selectable exercises plus non-deleted exercises appearing in a visible post's workout."""
    visible_post_sessions = (
        visible_posts(user_id)
        .with_only_columns(post.c.training_session_id)
        .where(post.c.training_session_id.is_not(None))
    )
    in_visible_post = sa.and_(
        exercise.c.deleted_at.is_(None),
        sa.exists(
            sa.select(1).where(
                session_exercise.c.exercise_id == exercise.c.id,
                session_exercise.c.session_id.in_(visible_post_sessions),
            )
        ),
    )
    return sa.or_(selectable_exercise(user_id), in_visible_post)


def present_exercise_image_url(
    exercise_id: int, image_url: str | None, picture_blob_name: str | None
) -> str | None:
    revision = blob_revision(picture_blob_name)
    if revision:
        return f"/api/v1/exercises/{exercise_id}/picture?v={revision}"
    return image_url


async def load_exercise_creators(
    session: AsyncSession, owner_ids: set[int]
) -> dict[int, ExerciseCreator]:
    if not owner_ids:
        return {}
    rows = await session.execute(
        sa.select(Profile.user_id, Profile.display_name).where(Profile.user_id.in_(owner_ids))
    )
    display_names = {row.user_id: row.display_name for row in rows}
    return {
        owner_id: ExerciseCreator(id=owner_id, display_name=display_names.get(owner_id))
        for owner_id in owner_ids
    }


def present_exercise(
    row: Mapping[str, Any],
    *,
    viewer_id: int | None = None,
    creator: ExerciseCreator | None = None,
) -> ExerciseResponse:
    data = dict(row)
    owner_id = data.get("user_id")
    data["is_custom"] = owner_id is not None
    data["is_creator"] = viewer_id is not None and owner_id == viewer_id
    data["creator"] = creator if (owner_id is not None and owner_id != viewer_id) else None
    data["image_url"] = present_exercise_image_url(
        data["id"], data.get("image_url"), data.get("picture_blob_name")
    )
    return ExerciseResponse.model_validate(data)


async def present_exercises_for_viewer(
    session: AsyncSession, rows: Sequence[Mapping[str, Any]], viewer_id: int
) -> dict[int, ExerciseResponse]:
    owner_ids = {
        row["user_id"]
        for row in rows
        if row.get("user_id") is not None and row["user_id"] != viewer_id
    }
    creators = await load_exercise_creators(session, owner_ids)
    return {
        row["id"]: present_exercise(
            row,
            viewer_id=viewer_id,
            creator=creators.get(row["user_id"]) if row.get("user_id") is not None else None,
        )
        for row in rows
    }


def present_exercise_summary(row: Mapping[str, Any]) -> ExerciseSummary:
    data = dict(row)
    data["is_custom"] = data.get("user_id") is not None
    data["image_url"] = present_exercise_image_url(
        data["id"], data.get("image_url"), data.get("picture_blob_name")
    )
    return ExerciseSummary.model_validate(data)


_EXERCISE_SUMMARY_COLUMNS = (
    exercise.c.id,
    exercise.c.user_id,
    exercise.c.name,
    exercise.c.activity_type,
    exercise.c.body_parts,
    exercise.c.target_muscles,
    exercise.c.equipments,
    exercise.c.image_url,
    exercise.c.picture_blob_name,
)


def is_bookmarked(user_id: int) -> ColumnElement[bool]:
    return sa.exists(
        sa.select(1).where(
            exercise_bookmark.c.user_id == user_id,
            exercise_bookmark.c.exercise_id == exercise.c.id,
        )
    )


def normalize_exercise_name(value: str) -> str:
    """Lowercase ASCII letters and digits; every other run of characters is one space."""
    return re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()


def _normalized_name(column: ColumnElement[str]) -> ColumnElement[str]:
    # Same rule as normalize_exercise_name, so "Push-up " matches "push up".
    return sa.func.trim(sa.func.regexp_replace(sa.func.lower(column), "[^a-z0-9]+", " ", "g"))


async def list_exercises(
    session: AsyncSession,
    user_id: int,
    limit: int,
    offset: int,
    muscle_group: str | None,
    name: str | None = None,
    body_part: Sequence[str] | str | None = None,
    activity_type: str | None = None,
    bookmarked: bool | None = None,
    origin: Literal["catalogue", "custom"] | None = None,
    exact_name: Sequence[str] | None = None,
) -> ExercisePage:
    # Project only list-card data; instructions/media variants remain in detail.
    bookmarked_expr = is_bookmarked(user_id)
    query = sa.select(*_EXERCISE_SUMMARY_COLUMNS, bookmarked_expr.label("bookmarked")).where(
        selectable_exercise(user_id)
    )
    if origin == "custom":
        query = query.where(exercise.c.user_id.is_not(None))
    elif origin == "catalogue":
        query = query.where(exercise.c.user_id.is_(None))
    if bookmarked is True:
        query = query.where(bookmarked_expr)
    elif bookmarked is False:
        query = query.where(~bookmarked_expr)
    if activity_type is not None:
        query = query.where(exercise.c.activity_type == activity_type)
    if name and name.strip():
        query = query.where(exercise.c.name.icontains(name.strip(), autoescape=True))
    names = sorted({normalize_exercise_name(value) for value in exact_name or []} - {""})
    if names:
        query = query.where(_normalized_name(exercise.c.name).in_(names))
    parts = [body_part] if isinstance(body_part, str) else (body_part or [])
    for column, values in (
        (exercise.c.target_muscles, [muscle_group] if muscle_group else []),
        (exercise.c.body_parts, parts),
    ):
        selected = sorted({value.strip().lower() for value in values if value.strip()})
        if selected:
            category = sa.func.unnest(column).table_valued("value").render_derived()
            query = query.where(
                sa.exists(
                    sa.select(1)
                    .select_from(category)
                    .where(sa.func.lower(sa.func.trim(category.c.value)).in_(selected))
                )
            )
    rows = (
        await session.execute(query.order_by(exercise.c.id).limit(limit).offset(offset))
    ).mappings()
    return ExercisePage(
        items=[present_exercise_summary(row) for row in rows], limit=limit, offset=offset
    )


async def _catalogue_options(session: AsyncSession, user_id: int, field: str) -> list[str]:
    visible = (
        sa.select(exercise.c[field].label("categories"))
        .where(selectable_exercise(user_id))
        .subquery()
    )
    category = sa.func.unnest(visible.c.categories).table_valued("value").render_derived()
    label = sa.func.trim(category.c.value)
    query = (
        sa.select(label)
        .select_from(visible.join(category, sa.true()))
        .where(label != "")
        .distinct()
        .order_by(label)
    )
    return list(await session.scalars(query))


async def list_muscle_groups(session: AsyncSession, user_id: int) -> MuscleGroupList:
    return MuscleGroupList(items=await _catalogue_options(session, user_id, "target_muscles"))


async def list_body_parts(session: AsyncSession, user_id: int) -> BodyPartList:
    return BodyPartList(items=await _catalogue_options(session, user_id, "body_parts"))


async def get_exercise(session: AsyncSession, user_id: int, exercise_id: int) -> ExerciseResponse:
    row = (
        (
            await session.execute(
                sa.select(exercise, is_bookmarked(user_id).label("bookmarked")).where(
                    exercise.c.id == exercise_id, accessible_exercise(user_id)
                )
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        raise TrainingNotFound
    return (await present_exercises_for_viewer(session, [row], user_id))[exercise_id]


async def set_exercise_bookmark(
    session: AsyncSession, user_id: int, exercise_id: int, bookmarked: bool
) -> ExerciseBookmarkResponse:
    try:
        found = await session.scalar(
            sa.select(exercise.c.id)
            .where(exercise.c.id == exercise_id, selectable_exercise(user_id))
            .with_for_update(read=True)
        )
        if found is None:
            raise TrainingNotFound
        if bookmarked:
            await session.execute(
                pg_insert(exercise_bookmark)
                .values(user_id=user_id, exercise_id=exercise_id)
                .on_conflict_do_nothing()
            )
        else:
            await session.execute(
                sa.delete(exercise_bookmark).where(
                    exercise_bookmark.c.user_id == user_id,
                    exercise_bookmark.c.exercise_id == exercise_id,
                )
            )
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return ExerciseBookmarkResponse(exercise_id=exercise_id, bookmarked=bookmarked)


def _routine_summary_query(user_id: int):
    count = (
        sa.select(sa.func.count())
        .where(routine_exercise.c.routine_id == routine.c.id)
        .correlate(routine)
        .scalar_subquery()
    )
    last = (
        sa.select(sa.func.max(training_session.c.ended_at))
        .where(
            training_session.c.routine_id == routine.c.id,
            training_session.c.user_id == user_id,
            training_session.c.ended_at.is_not(None),
        )
        .correlate(routine)
        .scalar_subquery()
    )
    return sa.select(
        routine.c.id,
        routine.c.name,
        routine.c.description.label("notes"),
        routine.c.picture_blob_name,
        count.label("exercise_count"),
        last.label("last_performed_at"),
    ).where(routine.c.user_id == user_id, routine.c.deleted_at.is_(None))


def _present_summary(row) -> RoutineSummary:
    name = row["picture_blob_name"]
    revision = blob_revision(name)
    return RoutineSummary(
        id=row["id"],
        name=row["name"],
        notes=row["notes"],
        exercise_count=row["exercise_count"],
        last_performed_at=row["last_performed_at"],
        image_url=f"/api/v1/routines/{row['id']}/picture?v={revision}" if revision else None,
    )


async def list_routines(
    session: AsyncSession, user_id: int, limit: int, offset: int, name: str | None = None
) -> RoutinePage:
    query = _routine_summary_query(user_id)
    if name and name.strip():
        query = query.where(routine.c.name.icontains(name.strip(), autoescape=True))
    rows = (
        await session.execute(query.order_by(routine.c.id).limit(limit).offset(offset))
    ).mappings()
    return RoutinePage(items=[_present_summary(row) for row in rows], limit=limit, offset=offset)


async def get_routine(
    session: AsyncSession, user_id: int, routine_id: int, weight_unit: WeightUnit = "kg"
) -> RoutineResponse:
    # Keep the template consistent across the batched reads while updates lock its parent.
    owner_row = (
        (
            await session.execute(
                sa.select(routine)
                .where(
                    routine.c.id == routine_id,
                    routine.c.user_id == user_id,
                    routine.c.deleted_at.is_(None),
                )
                .with_for_update(read=True)
            )
        )
        .mappings()
        .first()
    )
    if owner_row is None:
        raise TrainingNotFound
    slots = (
        (
            await session.execute(
                sa.select(routine_exercise)
                .where(routine_exercise.c.routine_id == routine_id)
                .order_by(routine_exercise.c.exercise_order, routine_exercise.c.id)
            )
        )
        .mappings()
        .all()
    )
    ids = [slot["id"] for slot in slots]
    exercise_rows = (
        (
            await session.execute(
                sa.select(exercise).where(
                    exercise.c.id.in_([slot["exercise_id"] for slot in slots]),
                    selectable_exercise(user_id),
                )
            )
        )
        .mappings()
        .all()
    )
    exercises = await present_exercises_for_viewer(session, exercise_rows, user_id)
    if any(slot["exercise_id"] not in exercises for slot in slots):
        raise TrainingNotFound
    defaults: dict[int, list[SetResponse]] = {}
    for row in (
        await session.execute(
            sa.select(routine_exercise_set)
            .where(routine_exercise_set.c.routine_exercise_id.in_(ids))
            .order_by(routine_exercise_set.c.set_number, routine_exercise_set.c.id)
        )
    ).mappings():
        defaults.setdefault(row["routine_exercise_id"], []).append(_present_set(row, weight_unit))
    previous = await last_configurations(
        session, user_id, [slot["exercise_id"] for slot in slots], weight_unit
    )
    summary = (
        (await session.execute(_routine_summary_query(user_id).where(routine.c.id == routine_id)))
        .mappings()
        .one()
    )
    return RoutineResponse(
        **_present_summary(summary).model_dump(),
        exercises=[
            RoutineExerciseResponse(
                id=slot["id"],
                exercise_order=slot["exercise_order"],
                exercise=exercises[slot["exercise_id"]],
                notes=slot["notes"],
                default_sets=defaults.get(slot["id"], []),
                sets=previous.get(slot["exercise_id"], defaults.get(slot["id"], [])),
                sets_source="latest_session" if slot["exercise_id"] in previous else "routine",
            )
            for slot in slots
        ],
    )


async def validate_exercises(
    session: AsyncSession, user_id: int, selections: Sequence[ExerciseSelection]
) -> None:
    requested = {item.exercise_id for item in selections}
    rows = (
        await session.execute(
            sa.select(exercise.c.id, exercise.c.activity_type).where(
                exercise.c.id.in_(requested), selectable_exercise(user_id)
            )
        )
    ).all()
    available = dict(rows)
    if requested != set(available):
        raise InvalidSelection
    for item in selections:
        for value in item.sets or []:
            try:
                value.validate_activity(available[item.exercise_id])
            except ValueError:
                raise InvalidSelection from None


async def create_routine(
    session: AsyncSession,
    user_id: int,
    data: RoutineCreate,
    weight_unit: WeightUnit = "kg",
    *,
    reserved_id: int | None = None,
    picture_blob_name: str | None = None,
) -> RoutineResponse:
    try:
        await validate_exercises(session, user_id, data.exercises)
        values = {
            "user_id": user_id,
            "name": data.name,
            "description": data.notes,
            "picture_blob_name": picture_blob_name,
        }
        if reserved_id is not None:
            values["id"] = reserved_id
        routine_id = await session.scalar(routine.insert().values(**values).returning(routine.c.id))
        for position, item in enumerate(data.exercises, 1):
            slot_id = await session.scalar(
                routine_exercise.insert()
                .values(
                    routine_id=routine_id, exercise_id=item.exercise_id, exercise_order=position
                )
                .returning(routine_exercise.c.id)
            )
            await replace_sets(session, slot_id, item.sets or [])
        response = await get_routine(session, user_id, routine_id, weight_unit)
        await session.commit()
        return response
    except Exception:
        await session.rollback()
        raise


async def _routine_exercise_rows(session: AsyncSession, routine_id: int) -> dict:
    result = await session.execute(
        sa.select(routine_exercise).where(routine_exercise.c.routine_id == routine_id)
    )
    return {row["id"]: row for row in result.mappings()}


async def _delete_routine_exercises(session: AsyncSession, slot_ids: set[int]) -> None:
    # Template rows are independent of performed exercise history.
    await session.execute(
        sa.delete(routine_exercise_set).where(
            routine_exercise_set.c.routine_exercise_id.in_(slot_ids)
        )
    )
    await session.execute(sa.delete(routine_exercise).where(routine_exercise.c.id.in_(slot_ids)))


async def _upsert_routine_exercise(
    session: AsyncSession,
    routine_id: int,
    existing: dict,
    item: ExerciseSelection,
    position: int,
) -> None:
    values = {"exercise_id": item.exercise_id, "exercise_order": position}
    if item.id is None:
        slot_id = await session.scalar(
            routine_exercise.insert()
            .values(routine_id=routine_id, **values)
            .returning(routine_exercise.c.id)
        )
        await replace_sets(session, slot_id, item.sets or [])
        return

    if existing[item.id]["exercise_id"] != item.exercise_id:
        await session.execute(
            sa.delete(routine_exercise_set).where(
                routine_exercise_set.c.routine_exercise_id == item.id
            )
        )
    await session.execute(
        sa.update(routine_exercise).where(routine_exercise.c.id == item.id).values(**values)
    )
    if item.sets is not None:
        await replace_sets(session, item.id, item.sets)


async def _replace_routine_exercises(
    session: AsyncSession, user_id: int, routine_id: int, items: Sequence[ExerciseSelection]
) -> None:
    await validate_exercises(session, user_id, items)
    existing = await _routine_exercise_rows(session, routine_id)
    retained = {item.id for item in items if item.id is not None}
    if not retained.issubset(existing):
        raise InvalidSelection
    await _delete_routine_exercises(session, existing.keys() - retained)
    for position, item in enumerate(items, 1):
        await _upsert_routine_exercise(session, routine_id, existing, item, position)


async def update_routine(
    session: AsyncSession,
    user_id: int,
    routine_id: int,
    data: RoutinePatch,
    weight_unit: WeightUnit = "kg",
) -> RoutineResponse:
    try:
        found = await session.scalar(
            sa.select(routine.c.id)
            .where(
                routine.c.id == routine_id,
                routine.c.user_id == user_id,
                routine.c.deleted_at.is_(None),
            )
            .with_for_update()
        )
        if found is None:
            raise TrainingNotFound
        if data.exercises is not None:
            await _replace_routine_exercises(session, user_id, routine_id, data.exercises)
        if data.name is not None:
            await session.execute(
                sa.update(routine).where(routine.c.id == routine_id).values(name=data.name)
            )
        if "notes" in data.model_fields_set:
            await session.execute(
                sa.update(routine).where(routine.c.id == routine_id).values(description=data.notes)
            )
        response = await get_routine(session, user_id, routine_id, weight_unit)
        await session.commit()
        return response
    except Exception:
        await session.rollback()
        raise


async def replace_sets(session: AsyncSession, slot_id: int, sets: Sequence[PlannedSet]) -> None:
    await session.execute(
        sa.delete(routine_exercise_set).where(routine_exercise_set.c.routine_exercise_id == slot_id)
    )
    if sets:
        await session.execute(
            routine_exercise_set.insert(),
            [
                {
                    "routine_exercise_id": slot_id,
                    "set_number": number,
                    "reps": item.reps,
                    "weight_kg": item.canonical_kg(),
                    "duration_seconds": item.duration_seconds,
                    "distance_km": item.distance_km,
                }
                for number, item in enumerate(sets, 1)
            ],
        )


def _present_set(row, unit: WeightUnit) -> SetResponse:
    value = SetResponse.model_validate(row)
    if value.weight_kg is not None:
        value.weight = WeightResponse(value=display_weight(value.weight_kg, unit), unit=unit)
    return value


async def get_last_configuration(
    session: AsyncSession, user_id: int, exercise_id: int, unit: WeightUnit = "kg"
) -> ExerciseConfiguration:
    await get_exercise(session, user_id, exercise_id)
    values = await last_configurations(session, user_id, [exercise_id], unit)
    return ExerciseConfiguration(exercise_id=exercise_id, sets=values.get(exercise_id, []))


async def replace_routine_from_session(
    session: AsyncSession, user_id: int, completed: SessionResponse
) -> None:
    if completed.routine_id is None or not completed.exercises:
        raise InvalidSelection
    found = await session.scalar(
        sa.select(routine.c.id)
        .where(
            routine.c.id == completed.routine_id,
            routine.c.user_id == user_id,
            routine.c.deleted_at.is_(None),
        )
        .with_for_update()
    )
    if found is None:
        raise InvalidSelection
    slots = sa.select(routine_exercise.c.id).where(
        routine_exercise.c.routine_id == completed.routine_id
    )
    await session.execute(
        routine_exercise_set.delete().where(routine_exercise_set.c.routine_exercise_id.in_(slots))
    )
    await session.execute(
        routine_exercise.delete().where(routine_exercise.c.routine_id == completed.routine_id)
    )
    for position, item in enumerate(completed.exercises, 1):
        slot_id = await session.scalar(
            routine_exercise.insert()
            .values(
                routine_id=completed.routine_id,
                exercise_id=item.exercise.id,
                exercise_order=position,
            )
            .returning(routine_exercise.c.id)
        )
        if item.sets:
            await session.execute(
                routine_exercise_set.insert(),
                [
                    {
                        "routine_exercise_id": slot_id,
                        "set_number": number,
                        "reps": value.reps,
                        "weight_kg": value.weight_kg,
                        "duration_seconds": value.duration_seconds,
                        "distance_km": value.distance_km,
                    }
                    for number, value in enumerate(item.sets, 1)
                ],
            )
