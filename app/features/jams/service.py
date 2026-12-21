"""Create Jams, share and open their links, and link each participant's own workout.

Link rules (DEC-05 as agreed for Kinetix-035): a link works while its Jam is open, that is
until the creator ends it and for at most 24 hours after creation. Only the creator's
accepted friends can join. Joining only adds membership: it never publishes a post or
starts a workout by itself.
"""

import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.features.accounts.models import Profile, User
from app.features.jams.errors import (
    JamActionForbidden,
    JamClosed,
    JamLinkNotFound,
    JamNotFound,
    JamNotFriends,
    JamRoutineUnavailable,
    JamWorkoutUnavailable,
)
from app.features.jams.models import jam, jam_link, jam_participant
from app.features.jams.schemas import (
    JamCreated,
    JamDetail,
    JamInvitation,
    JamLink,
    JamList,
    JamParticipant,
    JamPerson,
    JamProgress,
    JamProgressParticipant,
    JamSummary,
)
from app.features.notifications.inbox import record_notification
from app.features.posts.schemas import (
    WorkoutExercise,
    WorkoutSet,
    WorkoutTemplate,
    WorkoutTemplateExercise,
)
from app.features.posts.service import workout_exercises
from app.features.social.service import friend_ids_query
from app.features.training.models import (
    exercise,
    routine,
    routine_exercise,
    routine_exercise_set,
    session_draft,
)
from app.features.training.schemas import DraftSnapshot
from app.features.training.service import (
    is_bookmarked,
    present_exercise_image_url,
    present_exercises_for_viewer,
    selectable_exercise,
)
from app.features.training.units import display_weight

JAM_LIFETIME = timedelta(hours=24)
MAX_LISTED_JAMS = 20
profiles = Profile.__table__
users = User.__table__


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _is_open(row, now: datetime) -> bool:
    return row.ended_at is None and row.expires_at > now


def _end_reason(row, now: datetime) -> str | None:
    if row.ended_at is not None:
        # An end without a participant is the automatic close once everyone finished.
        return "ended_by_participant" if row.ended_by is not None else "everyone_finished"
    return "expired" if row.expires_at <= now else None


async def _people(session: AsyncSession, ids: set[int]) -> dict[int, JamPerson]:
    rows = {
        row.user_id: row
        for row in (
            await session.execute(
                sa.select(
                    profiles.c.user_id, profiles.c.display_name, profiles.c.picture_blob_name
                ).where(profiles.c.user_id.in_(ids))
            )
        ).all()
    }
    return {
        value: JamPerson(
            id=value,
            display_name=rows[value].display_name if value in rows else None,
            has_picture=value in rows and rows[value].picture_blob_name is not None,
        )
        for value in ids
    }


async def _new_link(session: AsyncSession, jam_id: int, expires_at: datetime) -> JamLink:
    token = secrets.token_urlsafe(32)
    await session.execute(jam_link.insert().values(token_hash=_token_hash(token), jam_id=jam_id))
    return JamLink(token=token, expires_at=expires_at)


async def _membership(session: AsyncSession, user_id: int, jam_id: int):
    return (
        await session.execute(
            sa.select(jam_participant.c.training_session_id).where(
                jam_participant.c.jam_id == jam_id, jam_participant.c.user_id == user_id
            )
        )
    ).first()


async def _jam_row(session: AsyncSession, jam_id: int, *, lock: str | None = None):
    query = sa.select(jam).where(jam.c.id == jam_id)
    if lock == "share":
        query = query.with_for_update(read=True)
    elif lock == "update":
        query = query.with_for_update()
    return (await session.execute(query)).first()


async def _summaries(session: AsyncSession, user_id: int, rows) -> list[JamSummary]:
    if not rows:
        return []
    counts = dict(
        (
            await session.execute(
                sa.select(jam_participant.c.jam_id, sa.func.count())
                .where(jam_participant.c.jam_id.in_([row.id for row in rows]))
                .group_by(jam_participant.c.jam_id)
            )
        ).all()
    )
    people = await _people(
        session,
        {row.creator_id for row in rows} | {row.ended_by for row in rows if row.ended_by},
    )
    now = datetime.now(UTC)
    return [
        JamSummary(
            id=row.id,
            title=row.title,
            creator=people[row.creator_id],
            created_at=row.created_at,
            expires_at=row.expires_at,
            ended_at=row.ended_at,
            ended_by=people.get(row.ended_by) if row.ended_by else None,
            end_reason=_end_reason(row, now),
            is_open=_is_open(row, now),
            is_creator=row.creator_id == user_id,
            participant_count=counts.get(row.id, 0),
        )
        for row in rows
    ]


async def _detail(session: AsyncSession, user_id: int, row) -> JamDetail:
    members = (
        await session.execute(
            sa.select(jam_participant)
            .where(jam_participant.c.jam_id == row.id)
            .order_by(jam_participant.c.joined_at, jam_participant.c.user_id)
        )
    ).all()
    people = await _people(session, {member.user_id for member in members})
    (summary,) = await _summaries(session, user_id, [row])
    return JamDetail(
        **summary.model_dump(),
        participants=[
            JamParticipant(
                person=people[member.user_id],
                joined_at=member.joined_at,
                finished=member.training_session_id is not None,
            )
            for member in members
        ],
        my_session_id=next((m.training_session_id for m in members if m.user_id == user_id), None),
    )


async def create_jam(session: AsyncSession, user_id: int, routine_id: int) -> JamCreated:
    """Start a Jam on one of the caller's routines, with the caller as first participant."""
    try:
        name = await session.scalar(
            sa.select(routine.c.name)
            .where(
                routine.c.id == routine_id,
                routine.c.user_id == user_id,
                routine.c.deleted_at.is_(None),
                sa.exists().where(routine_exercise.c.routine_id == routine.c.id),
            )
            .with_for_update(read=True)
        )
        if name is None:
            raise JamRoutineUnavailable
        now = datetime.now(UTC)
        jam_id = await session.scalar(
            jam.insert()
            .values(
                creator_id=user_id,
                routine_id=routine_id,
                title=name,
                created_at=now,
                expires_at=now + JAM_LIFETIME,
            )
            .returning(jam.c.id)
        )
        await session.execute(jam_participant.insert().values(jam_id=jam_id, user_id=user_id))
        row = await _jam_row(session, jam_id)
        link = await _new_link(session, jam_id, row.expires_at)
        result = JamCreated(jam=await _detail(session, user_id, row), link=link)
        await session.commit()
        return result
    except BaseException:
        await session.rollback()
        raise


async def list_jams(session: AsyncSession, user_id: int) -> JamList:
    """The caller's most recent Jams, newest first."""
    rows = (
        await session.execute(
            sa.select(jam)
            .join(jam_participant, jam_participant.c.jam_id == jam.c.id)
            .where(jam_participant.c.user_id == user_id)
            .order_by(jam.c.created_at.desc(), jam.c.id.desc())
            .limit(MAX_LISTED_JAMS)
        )
    ).all()
    return JamList(items=await _summaries(session, user_id, rows))


async def get_jam(session: AsyncSession, user_id: int, jam_id: int) -> JamDetail:
    row = await _jam_row(session, jam_id)
    if row is None or await _membership(session, user_id, jam_id) is None:
        raise JamNotFound
    return await _detail(session, user_id, row)


async def create_link(session: AsyncSession, user_id: int, jam_id: int) -> JamLink:
    """Another link to an open Jam; earlier links keep working until the Jam closes."""
    try:
        row = await _jam_row(session, jam_id, lock="share")
        if row is None or await _membership(session, user_id, jam_id) is None:
            raise JamNotFound
        if row.creator_id != user_id:
            raise JamActionForbidden
        if not _is_open(row, datetime.now(UTC)):
            raise JamClosed
        link = await _new_link(session, jam_id, row.expires_at)
        await session.commit()
        return link
    except BaseException:
        await session.rollback()
        raise


async def end_jam(session: AsyncSession, user_id: int, jam_id: int) -> JamDetail:
    """End the Jam for everyone (Kinetix-043): any participant may, not only the creator.

    Its links stop working and nobody can start its workout any more. Ending an ended or
    expired Jam changes nothing, so the first end time and who ended it are kept.

    Unfinished workouts (DEC-06, provisional): a participant who is still training keeps
    their draft and can finish it; it stays in their history and linked to the Jam. Nothing
    is generated or completed on anyone's behalf.
    """
    try:
        row = await _jam_row(session, jam_id, lock="update")
        if row is None or await _membership(session, user_id, jam_id) is None:
            raise JamNotFound
        now = datetime.now(UTC)
        if _is_open(row, now):
            await session.execute(
                jam.update().where(jam.c.id == jam_id).values(ended_at=now, ended_by=user_id)
            )
            recipient_ids = (
                await session.scalars(
                    sa.select(jam_participant.c.user_id)
                    .join(users, users.c.id == jam_participant.c.user_id)
                    .where(
                        jam_participant.c.jam_id == jam_id,
                        jam_participant.c.user_id != user_id,
                        users.c.status == "active",
                    )
                )
            ).all()
            for recipient_id in recipient_ids:
                await record_notification(
                    session, int(recipient_id), user_id, "jam_ended", jam_id, row.title
                )
            row = await _jam_row(session, jam_id)
        result = await _detail(session, user_id, row)
        await session.commit()
        return result
    except BaseException:
        await session.rollback()
        raise


async def _linked_jam(session: AsyncSession, token: str, *, lock: str | None = None):
    jam_id = await session.scalar(
        sa.select(jam_link.c.jam_id).where(jam_link.c.token_hash == _token_hash(token))
    )
    if jam_id is None:
        raise JamLinkNotFound
    return await _jam_row(session, jam_id, lock=lock)


async def _require_joinable(session: AsyncSession, user_id: int, row) -> None:
    if not _is_open(row, datetime.now(UTC)):
        raise JamClosed
    creator_active = await session.scalar(
        sa.select(users.c.id).where(users.c.id == row.creator_id, users.c.status == "active")
    )
    if creator_active is None:
        raise JamClosed
    is_friend = await session.scalar(
        sa.select(sa.literal(row.creator_id).in_(friend_ids_query(user_id)))
    )
    if not is_friend:
        raise JamNotFriends


async def preview_invitation(session: AsyncSession, user_id: int, token: str) -> JamInvitation:
    """What the link opens, so the person can confirm before joining."""
    row = await _linked_jam(session, token)
    joined = await _membership(session, user_id, row.id) is not None
    if not joined:
        await _require_joinable(session, user_id, row)
    (summary,) = await _summaries(session, user_id, [row])
    return JamInvitation(
        jam_id=row.id,
        title=row.title,
        creator=summary.creator,
        participant_count=summary.participant_count,
        expires_at=row.expires_at,
        already_joined=joined,
    )


async def join_jam(session: AsyncSession, user_id: int, token: str) -> JamDetail:
    """Add the caller to the link's Jam. Joining again returns the same Jam unchanged."""
    try:
        # A shared lock keeps the creator from ending the Jam while this join commits.
        row = await _linked_jam(session, token, lock="share")
        if await _membership(session, user_id, row.id) is None:
            await _require_joinable(session, user_id, row)
            await session.execute(jam_participant.insert().values(jam_id=row.id, user_id=user_id))
        result = await _detail(session, user_id, row)
        await session.commit()
        return result
    except BaseException:
        await session.rollback()
        raise


async def get_workout(session: AsyncSession, user_id: int, jam_id: int) -> WorkoutTemplate:
    """The Jam's routine as a workout the caller can start; their unavailable exercises are
    listed as skipped."""
    row = await _jam_row(session, jam_id)
    if row is None or await _membership(session, user_id, jam_id) is None:
        raise JamNotFound
    if not _is_open(row, datetime.now(UTC)):
        raise JamClosed
    available = await session.scalar(
        sa.select(routine.c.id).where(
            routine.c.id == row.routine_id, routine.c.deleted_at.is_(None)
        )
    )
    if available is None:
        raise JamWorkoutUnavailable
    slots = (
        await session.execute(
            sa.select(routine_exercise.c.id, routine_exercise.c.exercise_id, exercise.c.name)
            .join(exercise, exercise.c.id == routine_exercise.c.exercise_id)
            .where(routine_exercise.c.routine_id == row.routine_id)
            .order_by(routine_exercise.c.exercise_order, routine_exercise.c.id)
        )
    ).all()
    rows = (
        (
            await session.execute(
                sa.select(exercise, is_bookmarked(user_id).label("bookmarked")).where(
                    exercise.c.id.in_([slot.exercise_id for slot in slots]),
                    selectable_exercise(user_id),
                )
            )
        )
        .mappings()
        .all()
    )
    selectable = await present_exercises_for_viewer(session, rows, user_id)
    sets: dict[int, list[WorkoutSet]] = {}
    for item in await session.execute(
        sa.select(routine_exercise_set)
        .where(routine_exercise_set.c.routine_exercise_id.in_([slot.id for slot in slots]))
        .order_by(routine_exercise_set.c.set_number, routine_exercise_set.c.id)
    ):
        sets.setdefault(item.routine_exercise_id, []).append(
            WorkoutSet(
                set_number=item.set_number,
                reps=item.reps,
                weight_kg=None if item.weight_kg is None else display_weight(item.weight_kg, "kg"),
                duration_seconds=item.duration_seconds,
                distance_km=item.distance_km,
            )
        )
    exercises = []
    skipped = []
    for slot in slots:
        if slot.exercise_id in selectable:
            exercises.append(
                WorkoutTemplateExercise(
                    exercise=selectable[slot.exercise_id], sets=sets.get(slot.id, [])
                )
            )
        else:
            skipped.append(slot.name)
    return WorkoutTemplate(title=row.title, exercises=exercises, skipped_exercises=skipped)


async def draft_jam_id(session: AsyncSession, user_id: int, client_session_id: UUID) -> int | None:
    """The Jam a user's draft belongs to, for live updates."""
    value = await session.scalar(
        sa.select(session_draft.c.snapshot["jam_id"].as_integer()).where(
            session_draft.c.user_id == user_id,
            session_draft.c.client_session_id == client_session_id,
        )
    )
    return int(value) if value is not None else None


async def is_participant(session: AsyncSession, user_id: int, jam_id: int) -> bool:
    return await _membership(session, user_id, jam_id) is not None


async def closed_by_finishing(session: AsyncSession, jam_id: int) -> bool:
    """Whether the Jam closed because everyone finished (see record_workout)."""
    row = await _jam_row(session, jam_id)
    return row is not None and _end_reason(row, datetime.now(UTC)) == "everyone_finished"


async def can_start_workout(session: AsyncSession, user_id: int, jam_id: int) -> bool:
    """A new Jam workout needs a participant and an open Jam; drafts already started
    keep syncing and can be finished after the Jam ends (DEC-06, provisional)."""
    row = await _jam_row(session, jam_id)
    return (
        row is not None
        and _is_open(row, datetime.now(UTC))
        and await is_participant(session, user_id, jam_id)
    )


async def record_workout(
    session: AsyncSession, user_id: int, jam_id: int, training_session_id: int
) -> bool:
    """Link a participant's first completed workout to the Jam, inside the caller's
    transaction. Later workouts leave the first link in place.

    When this was the last unfinished participant of a Jam with two or more people, the
    Jam closes by itself: everyone has trained together. Returns whether that happened."""
    await session.execute(
        jam_participant.update()
        .where(
            jam_participant.c.jam_id == jam_id,
            jam_participant.c.user_id == user_id,
            jam_participant.c.training_session_id.is_(None),
        )
        .values(training_session_id=training_session_id)
    )
    row = await _jam_row(session, jam_id, lock="update")
    now = datetime.now(UTC)
    if row is None or not _is_open(row, now):
        return False
    total, finished = (
        await session.execute(
            sa.select(
                sa.func.count(),
                sa.func.count(jam_participant.c.training_session_id),
            ).where(jam_participant.c.jam_id == jam_id)
        )
    ).one()
    if total < 2 or finished < total:
        return False
    await session.execute(jam.update().where(jam.c.id == jam_id).values(ended_at=now))
    return True


async def _draft_exercises(
    session: AsyncSession, viewer_id: int, jam_id: int, user_ids: set[int]
) -> dict[int, list[WorkoutExercise]]:
    """Confirmed sets of the participants' workouts in progress for this Jam. Drafts sync
    each confirmed set, so this follows friends while they train."""
    if not user_ids:
        return {}
    drafts: dict[int, DraftSnapshot] = {}
    for row in await session.execute(
        sa.select(session_draft.c.user_id, session_draft.c.snapshot).where(
            session_draft.c.user_id.in_(user_ids),
            session_draft.c.completed_session_id.is_(None),
            session_draft.c.snapshot["jam_id"].as_integer() == jam_id,
        )
    ):
        try:
            drafts[row.user_id] = DraftSnapshot.model_validate(row.snapshot)
        except ValueError:
            continue
    ids = {item.exercise_id for draft in drafts.values() for item in draft.exercises}
    names = {
        row.id: row
        for row in (
            await session.execute(
                sa.select(
                    exercise.c.id,
                    exercise.c.name,
                    sa.case((exercise.c.deleted_at.is_(None), exercise.c.image_url)).label(
                        "image_url"
                    ),
                    sa.case((exercise.c.deleted_at.is_(None), exercise.c.picture_blob_name)).label(
                        "picture_blob_name"
                    ),
                ).where(exercise.c.id.in_(ids))
            )
        ).all()
    }
    result: dict[int, list[WorkoutExercise]] = {}
    for user_id, draft in drafts.items():
        items = []
        for item in draft.exercises:
            if item.exercise_id not in names:
                continue
            done = [value for value in item.sets if value.completed]
            items.append(
                WorkoutExercise(
                    exercise_id=item.exercise_id,
                    name=names[item.exercise_id].name,
                    image_url=present_exercise_image_url(
                        item.exercise_id,
                        names[item.exercise_id].image_url,
                        names[item.exercise_id].picture_blob_name,
                    ),
                    sets=[
                        WorkoutSet(
                            set_number=number,
                            reps=value.reps,
                            weight_kg=None
                            if (kg := value.canonical_kg()) is None
                            else display_weight(kg, "kg"),
                            duration_seconds=value.duration_seconds,
                            distance_km=value.distance_km,
                        )
                        for number, value in enumerate(done, 1)
                    ],
                )
            )
        result[user_id] = items
    return result


async def get_progress(session: AsyncSession, user_id: int, jam_id: int) -> JamProgress:
    """What each participant has done so far: sets of their workout in progress, or of
    their finished workout for this Jam."""
    if (
        await _jam_row(session, jam_id) is None
        or await _membership(session, user_id, jam_id) is None
    ):
        raise JamNotFound
    members = (
        await session.execute(
            sa.select(jam_participant)
            .where(jam_participant.c.jam_id == jam_id)
            .order_by(jam_participant.c.joined_at, jam_participant.c.user_id)
        )
    ).all()
    finished = await workout_exercises(
        session,
        {member.training_session_id for member in members if member.training_session_id},
    )
    training = await _draft_exercises(
        session,
        user_id,
        jam_id,
        {member.user_id for member in members if member.training_session_id is None},
    )
    people = await _people(session, {member.user_id for member in members})
    participants = []
    for member in members:
        if member.training_session_id is not None:
            status, items = "finished", finished.get(member.training_session_id, [])
        elif member.user_id in training:
            status, items = "training", training[member.user_id]
        else:
            status, items = "joined", []
        participants.append(
            JamProgressParticipant(person=people[member.user_id], status=status, exercises=items)
        )
    return JamProgress(participants=participants)
