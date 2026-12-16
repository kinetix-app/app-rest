"""Feed, workout posts, likes and comments; blob I/O stays outside database transactions."""

import asyncio
from collections.abc import Sequence
from decimal import Decimal
from typing import Literal
from uuid import uuid4

import sqlalchemy as sa
from azure.core.exceptions import ResourceNotFoundError
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.storage.azure import BlobStorage
from app.features.accounts.models import Profile, User
from app.features.jams.models import jam, jam_participant
from app.features.leagues.membership import active_membership, eligible_at_close
from app.features.leagues.models import league, league_member, league_round
from app.features.leagues.result_models import league_result
from app.features.leagues.scoring_rules import SCORING_RULE_COLUMNS, ScoringRules
from app.features.notifications.inbox import Notification, record_notification
from app.features.posts.errors import (
    CommentNotFound,
    EmptyPost,
    InvalidPostTarget,
    JamMismatch,
    JamPostNotPublic,
    LeagueResultAlreadyShared,
    LeagueResultUnavailable,
    LeagueUnavailable,
    MediaMissing,
    MediaStorageUnavailable,
    PostActionForbidden,
    PostNotFound,
    WorkoutAlreadyShared,
    WorkoutUnavailable,
)
from app.features.posts.media import (
    MAX_POST_IMAGE_BYTES,
    POSTS_PATH,
    STORAGE_ERRORS,
    blob_prefix,
    cleanup_media,
    normalize_post_image,
)
from app.features.posts.models import (
    FileType,
    PostType,
    PostVisibility,
    file,
    post,
    post_comment,
    post_like,
)
from app.features.posts.schemas import (
    FEED_DESCRIPTION_LIMIT,
    CollaboratorWorkout,
    CollaboratorWorkouts,
    CommentPage,
    CommentResponse,
    LeagueResultOptions,
    LeagueResultStanding,
    LeagueResultSummary,
    LikeResponse,
    PostAuthor,
    PostMedia,
    PostPage,
    PostResponse,
    UnsavedCustomExercise,
    WorkoutDetail,
    WorkoutExercise,
    WorkoutJam,
    WorkoutOptions,
    WorkoutSet,
    WorkoutSummary,
    WorkoutTemplate,
    WorkoutTemplateExercise,
)
from app.features.posts.visibility import (
    active_league_ids as _active_league_ids,
)
from app.features.posts.visibility import (
    visible_posts as _visible_posts,
)
from app.features.social.service import friend_ids_query
from app.features.training.models import (
    exercise,
    exercise_set,
    saved_custom_exercise,
    session_exercise,
    training_session,
)
from app.features.training.service import (
    is_bookmarked,
    present_exercise_image_url,
    present_exercises_for_viewer,
    selectable_exercise,
)
from app.features.training.units import display_weight

users = User.__table__
profiles = Profile.__table__
FeedScope = Literal["everyone", "friends"]


async def _visible_owner(
    session: AsyncSession, user_id: int, post_id: int, *, lock: str | None = None
) -> int:
    """Return the post owner, locking the post row so concurrent deletion serializes."""
    query = _visible_posts(user_id).with_only_columns(post.c.user_id).where(post.c.id == post_id)
    if lock == "share":
        query = query.with_for_update(read=True, of=post)
    elif lock == "update":
        query = query.with_for_update(of=post)
    owner = await session.scalar(query)
    if owner is None:
        raise PostNotFound
    return owner


async def _authors(session: AsyncSession, ids: set[int]) -> dict[int, PostAuthor]:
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
        value: PostAuthor(
            id=value,
            display_name=rows[value].display_name if value in rows else None,
            has_picture=value in rows and rows[value].picture_blob_name is not None,
        )
        for value in ids
    }


async def _workouts(session: AsyncSession, ids: set[int]) -> dict[int, WorkoutSummary]:
    if not ids:
        return {}
    names: dict[int, list[str]] = {}
    for row in (
        await session.execute(
            sa.select(session_exercise.c.session_id, exercise.c.name)
            .join(exercise, exercise.c.id == session_exercise.c.exercise_id)
            .where(session_exercise.c.session_id.in_(ids))
            .order_by(
                session_exercise.c.session_id,
                session_exercise.c.exercise_order,
                session_exercise.c.id,
            )
        )
    ).all():
        names.setdefault(row.session_id, []).append(row.name)
    totals = {
        row.session_id: row
        for row in (
            await session.execute(
                sa.select(
                    session_exercise.c.session_id,
                    sa.func.count(exercise_set.c.id).label("set_count"),
                    sa.func.coalesce(sa.func.sum(exercise_set.c.reps), 0).label("total_reps"),
                    sa.func.coalesce(
                        sa.func.sum(exercise_set.c.reps * exercise_set.c.weight_kg), 0
                    ).label("volume"),
                )
                .join(exercise_set, exercise_set.c.session_exercise_id == session_exercise.c.id)
                .where(session_exercise.c.session_id.in_(ids))
                .group_by(session_exercise.c.session_id)
            )
        ).all()
    }
    jams = await _workout_jams(session, ids)
    result = {}
    for row in (
        await session.execute(
            sa.select(training_session).where(
                training_session.c.id.in_(ids), training_session.c.ended_at.is_not(None)
            )
        )
    ).mappings():
        total = totals.get(row["id"])
        result[row["id"]] = WorkoutSummary(
            session_id=row["id"],
            title=row["title"],
            activity_type=row["activity_type"],
            started_at=row["started_at"],
            ended_at=row["ended_at"],
            duration_seconds=max(0, int((row["ended_at"] - row["started_at"]).total_seconds())),
            exercise_count=len(names.get(row["id"], [])),
            set_count=total.set_count if total else 0,
            total_reps=int(total.total_reps) if total else 0,
            total_volume_kg=display_weight(Decimal(total.volume if total else 0), "kg"),
            exercises=names.get(row["id"], []),
            jam=jams.get(row["id"]),
        )
    return result


async def _workout_jams(session: AsyncSession, ids: set[int]) -> dict[int, WorkoutJam]:
    """Jam of each workout linked to one, with the other participants as partners."""
    links = (
        await session.execute(
            sa.select(
                jam_participant.c.training_session_id,
                jam_participant.c.user_id,
                jam.c.id,
                jam.c.title,
            )
            .join(jam, jam.c.id == jam_participant.c.jam_id)
            .where(jam_participant.c.training_session_id.in_(ids))
        )
    ).all()
    if not links:
        return {}
    members = (
        await session.execute(
            sa.select(jam_participant.c.jam_id, jam_participant.c.user_id)
            .where(jam_participant.c.jam_id.in_({link.id for link in links}))
            .order_by(jam_participant.c.joined_at, jam_participant.c.user_id)
        )
    ).all()
    people = await _authors(session, {member.user_id for member in members})
    return {
        link.training_session_id: WorkoutJam(
            id=link.id,
            title=link.title,
            partners=[
                people[member.user_id]
                for member in members
                if member.jam_id == link.id and member.user_id != link.user_id
            ],
        )
        for link in links
    }


async def workout_exercises(
    session: AsyncSession, session_ids: set[int]
) -> dict[int, list[WorkoutExercise]]:
    """Recorded exercises and sets of completed workouts, in the order they were done.
    Callers must already have checked that the viewer may see these workouts."""
    exercises: dict[int, dict[int, WorkoutExercise]] = {}
    if not session_ids:
        return {}
    rows = await session.execute(
        sa.select(
            session_exercise.c.session_id,
            session_exercise.c.id,
            exercise.c.id.label("exercise_id"),
            exercise.c.name,
            sa.case((exercise.c.deleted_at.is_(None), exercise.c.image_url)).label("image_url"),
            sa.case((exercise.c.deleted_at.is_(None), exercise.c.picture_blob_name)).label(
                "picture_blob_name"
            ),
            exercise_set.c.set_number,
            exercise_set.c.reps,
            exercise_set.c.weight_kg,
            exercise_set.c.duration_seconds,
            exercise_set.c.distance_km,
        )
        .join(exercise, exercise.c.id == session_exercise.c.exercise_id)
        .outerjoin(exercise_set, exercise_set.c.session_exercise_id == session_exercise.c.id)
        .where(session_exercise.c.session_id.in_(session_ids))
        .order_by(
            session_exercise.c.session_id,
            session_exercise.c.exercise_order,
            session_exercise.c.id,
            exercise_set.c.set_number,
            exercise_set.c.id,
        )
    )
    for row in rows:
        item = exercises.setdefault(row.session_id, {}).setdefault(
            row.id,
            WorkoutExercise(
                exercise_id=row.exercise_id,
                name=row.name,
                image_url=present_exercise_image_url(
                    row.exercise_id, row.image_url, row.picture_blob_name
                ),
                sets=[],
            ),
        )
        if row.set_number is not None:
            item.sets.append(
                WorkoutSet(
                    set_number=row.set_number,
                    reps=row.reps,
                    weight_kg=None
                    if row.weight_kg is None
                    else display_weight(row.weight_kg, "kg"),
                    duration_seconds=row.duration_seconds,
                    distance_km=row.distance_km,
                )
            )
    return {key: list(value.values()) for key, value in exercises.items()}


def _shown_workout(summary: WorkoutSummary | None, jam_id: int | None) -> WorkoutSummary | None:
    """A post shows its workout's Jam only when the author chose to when sharing."""
    if summary is None or summary.jam is None or summary.jam.id == jam_id:
        return summary
    return summary.model_copy(update={"jam": None})


def _league_result_base_query() -> sa.Select:
    return (
        sa.select(
            league_result.c.id,
            league_result.c.league_id,
            league_result.c.round_id,
            league_result.c.snapshot,
            league.c.name.label("league_name"),
            league.c.timezone,
            league_round.c.start_at,
            league_round.c.end_at,
            league_round.c.round_frequency,
            *(league_round.c[name] for name in SCORING_RULE_COLUMNS),
        )
        .select_from(league_result)
        .join(league_round, league_round.c.id == league_result.c.round_id)
        .join(league, league.c.id == league_result.c.league_id)
    )


def _build_league_result_summary(row, author_id: int) -> LeagueResultSummary:
    snapshot = row["snapshot"]
    loser_ids = [int(uid) for uid in snapshot.get("loser_user_ids", []) if isinstance(uid, int)]
    loser_set = set(loser_ids)
    standings = [
        LeagueResultStanding(
            user_id=int(entry["user_id"]),
            display_name=entry.get("display_name"),
            score=str(entry["score"]),
            position=int(entry["position"]),
            is_loser=int(entry["user_id"]) in loser_set,
        )
        for entry in snapshot.get("standings", [])
    ]
    author_entry = next((entry for entry in standings if entry.user_id == author_id), None)
    loser_names = [
        entry.display_name for entry in standings if entry.is_loser and entry.display_name
    ]
    options = snapshot.get("penalty_options") or []
    selected_index = snapshot.get("selected_penalty_index")
    selected_penalty = (
        str(options[selected_index])
        if isinstance(selected_index, int) and 0 <= selected_index < len(options)
        else None
    )
    return LeagueResultSummary(
        result_id=row["id"],
        league_id=row["league_id"],
        league_name=row["league_name"],
        round_id=row["round_id"],
        round_frequency=row["round_frequency"],
        scoring_rules=ScoringRules.from_columns(row),
        start_at=row["start_at"],
        end_at=row["end_at"],
        timezone=row["timezone"],
        author_score=author_entry.score if author_entry else None,
        author_position=author_entry.position if author_entry else None,
        author_is_loser=author_id in loser_set,
        participant_count=len(standings),
        loser_user_ids=loser_ids,
        loser_names=loser_names,
        standings=standings,
        selected_penalty=selected_penalty,
    )


async def _league_results(session: AsyncSession, ids: set[int]) -> dict[int, object]:
    if not ids:
        return {}
    return {
        row["id"]: row
        for row in (
            await session.execute(_league_result_base_query().where(league_result.c.id.in_(ids)))
        ).mappings()
    }


async def _league_names(session: AsyncSession, ids: set[int]) -> dict[int, str]:
    if not ids:
        return {}
    return dict(
        (
            await session.execute(sa.select(league.c.id, league.c.name).where(league.c.id.in_(ids)))
        ).all()
    )


def _format_description(text: str, *, truncate: bool) -> tuple[str, bool]:
    if truncate and len(text) > FEED_DESCRIPTION_LIMIT:
        return text[:FEED_DESCRIPTION_LIMIT], True
    return text, False


async def _hydrate(
    session: AsyncSession,
    user_id: int,
    rows: Sequence,
    *,
    truncate_description: bool = False,
) -> list[PostResponse]:
    if not rows:
        return []
    post_ids = [row["id"] for row in rows]
    authors = await _authors(session, {row["user_id"] for row in rows})
    workouts = await _workouts(
        session, {row["training_session_id"] for row in rows if row["training_session_id"]}
    )
    league_result_rows = await _league_results(
        session, {row["league_result_id"] for row in rows if row["league_result_id"]}
    )
    league_names = await _league_names(
        session, {row["league_id"] for row in rows if row["league_id"]}
    )
    media: dict[int, list[PostMedia]] = {}
    for row in (
        await session.execute(
            sa.select(file.c.id, file.c.post_id, file.c.type, file.c.order)
            .where(file.c.post_id.in_(post_ids))
            .order_by(file.c.post_id, file.c.order, file.c.id)
        )
    ).all():
        media.setdefault(row.post_id, []).append(
            PostMedia(
                id=row.id,
                type=row.type,
                order=row.order,
                url=f"{POSTS_PATH}/{row.post_id}/media/{row.id}",
            )
        )
    likes = dict(
        (
            await session.execute(
                sa.select(post_like.c.post_id, sa.func.count())
                .where(post_like.c.post_id.in_(post_ids))
                .group_by(post_like.c.post_id)
            )
        ).all()
    )
    comments = dict(
        (
            await session.execute(
                sa.select(post_comment.c.post_id, sa.func.count())
                .where(post_comment.c.post_id.in_(post_ids))
                .group_by(post_comment.c.post_id)
            )
        ).all()
    )
    liked = set(
        await session.scalars(
            sa.select(post_like.c.post_id).where(
                post_like.c.post_id.in_(post_ids), post_like.c.user_id == user_id
            )
        )
    )
    hydrated: list[PostResponse] = []
    for row in rows:
        description, description_truncated = _format_description(
            row["text"], truncate=truncate_description
        )
        hydrated.append(
            PostResponse(
                id=row["id"],
                caption=row["caption"],
                description=description,
                description_truncated=description_truncated,
                text=description,
                visibility=row["visibility"],
                type=row["type"],
                created_at=row["created_at"],
                author=authors[row["user_id"]],
                workout=_shown_workout(workouts.get(row["training_session_id"]), row["jam_id"]),
                league_id=row["league_id"],
                league_name=league_names.get(row["league_id"]),
                league_result=(
                    _build_league_result_summary(
                        league_result_rows[row["league_result_id"]], row["user_id"]
                    )
                    if row["league_result_id"] in league_result_rows
                    else None
                ),
                media=media.get(row["id"], []),
                like_count=likes.get(row["id"], 0),
                comment_count=comments.get(row["id"], 0),
                liked_by_me=row["id"] in liked,
                is_mine=row["user_id"] == user_id,
            )
        )
    return hydrated


async def list_feed(
    session: AsyncSession,
    user_id: int,
    limit: int,
    before_id: int | None,
    scope: FeedScope = "everyone",
) -> PostPage:
    query = _visible_posts(user_id).order_by(post.c.id.desc()).limit(limit + 1)
    if scope == "friends":
        # Own posts, friends' posts, and posts linked to the caller's active leagues
        # appear in the social feed while _visible_posts enforces audience rules.
        query = query.where(
            sa.or_(
                post.c.user_id == user_id,
                post.c.user_id.in_(friend_ids_query(user_id)),
                sa.and_(
                    post.c.league_id.is_not(None),
                    post.c.league_id.in_(_active_league_ids(user_id)),
                ),
            )
        )
    if before_id is not None:
        query = query.where(post.c.id < before_id)
    rows = (await session.execute(query)).mappings().all()
    page = rows[:limit]
    return PostPage(
        items=await _hydrate(session, user_id, page, truncate_description=True),
        next_before_id=page[-1]["id"] if len(rows) > limit else None,
    )


async def get_post(session: AsyncSession, user_id: int, post_id: int) -> PostResponse:
    row = (
        (await session.execute(_visible_posts(user_id).where(post.c.id == post_id)))
        .mappings()
        .first()
    )
    if row is None:
        raise PostNotFound
    return (await _hydrate(session, user_id, [row]))[0]


async def get_post_workout(session: AsyncSession, user_id: int, post_id: int) -> WorkoutDetail:
    """Exercises and sets of the workout a visible post shares; 404 for free posts."""
    session_id = await session.scalar(
        _visible_posts(user_id)
        .with_only_columns(post.c.training_session_id)
        .where(post.c.id == post_id)
    )
    summary = (await _workouts(session, {session_id})).get(session_id) if session_id else None
    if summary is None:
        raise PostNotFound
    exercises = (await workout_exercises(session, {session_id})).get(session_id, [])
    return WorkoutDetail(**summary.model_dump(), detailed_exercises=exercises)


async def get_collaborator_workouts(
    session: AsyncSession, user_id: int, post_id: int
) -> CollaboratorWorkouts:
    """Each Jam participant's own completed workout for a visible collaborative post.

    Only posts that show the workout was done together (``jam_id`` set) have them; other
    posts are 404. Participants who never finished are left out: nothing is invented."""
    row = (
        await session.execute(
            _visible_posts(user_id)
            .with_only_columns(post.c.user_id, post.c.jam_id)
            .where(post.c.id == post_id)
        )
    ).first()
    if row is None or row.jam_id is None:
        raise PostNotFound
    members = (
        await session.execute(
            sa.select(jam_participant.c.user_id, jam_participant.c.training_session_id)
            .where(
                jam_participant.c.jam_id == row.jam_id,
                jam_participant.c.training_session_id.is_not(None),
            )
            .order_by(
                jam_participant.c.user_id != row.user_id,
                jam_participant.c.joined_at,
                jam_participant.c.user_id,
            )
        )
    ).all()
    ids = {member.training_session_id for member in members}
    summaries = await _workouts(session, ids)
    exercises = await workout_exercises(session, ids)
    people = await _authors(session, {member.user_id for member in members})
    items = [
        CollaboratorWorkout(
            person=people[member.user_id],
            is_author=member.user_id == row.user_id,
            workout=WorkoutDetail(
                **summaries[member.training_session_id].model_dump(),
                detailed_exercises=exercises.get(member.training_session_id, []),
            ),
        )
        for member in members
        if member.user_id in people and member.training_session_id in summaries
    ]
    return CollaboratorWorkouts(items=items)


async def get_workout_template(
    session: AsyncSession, user_id: int, post_id: int
) -> WorkoutTemplate:
    workout = await get_post_workout(session, user_id, post_id)
    ids = {item.exercise_id for item in workout.detailed_exercises}
    rows = (
        (
            await session.execute(
                sa.select(
                    exercise,
                    is_bookmarked(user_id).label("bookmarked"),
                    selectable_exercise(user_id).label("is_selectable"),
                ).where(exercise.c.id.in_(ids), exercise.c.deleted_at.is_(None))
            )
        )
        .mappings()
        .all()
        if ids
        else []
    )
    presented = await present_exercises_for_viewer(session, rows, user_id)
    is_selectable_by_id = {row["id"]: bool(row["is_selectable"]) for row in rows}
    exercises = []
    skipped = []
    unsaved_by_id: dict[int, UnsavedCustomExercise] = {}
    for item in workout.detailed_exercises:
        ex_response = presented.get(item.exercise_id)
        if ex_response is not None:
            exercises.append(WorkoutTemplateExercise(exercise=ex_response, sets=item.sets))
            if (
                not is_selectable_by_id[ex_response.id]
                and ex_response.is_custom
                and ex_response.id not in unsaved_by_id
            ):
                unsaved_by_id[ex_response.id] = UnsavedCustomExercise(
                    id=ex_response.id, name=ex_response.name
                )
        else:
            skipped.append(item.name)
    return WorkoutTemplate(
        title=workout.title,
        exercises=exercises,
        skipped_exercises=skipped,
        unsaved_custom_exercises=list(unsaved_by_id.values()),
    )


async def save_workout_template_exercises(
    session: AsyncSession, user_id: int, post_id: int
) -> WorkoutTemplate:
    try:
        session_id = await session.scalar(
            _visible_posts(user_id)
            .with_only_columns(post.c.training_session_id)
            .where(post.c.id == post_id)
        )
        if session_id is None:
            raise PostNotFound
        custom_ids = list(
            await session.scalars(
                sa.select(exercise.c.id)
                .distinct()
                .select_from(
                    session_exercise.join(exercise, exercise.c.id == session_exercise.c.exercise_id)
                )
                .where(
                    session_exercise.c.session_id == session_id,
                    exercise.c.deleted_at.is_(None),
                    exercise.c.user_id.is_not(None),
                    exercise.c.user_id != user_id,
                )
            )
        )
        if custom_ids:
            await session.execute(
                insert(saved_custom_exercise)
                .values([{"user_id": user_id, "exercise_id": eid} for eid in custom_ids])
                .on_conflict_do_nothing()
            )
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return await get_workout_template(session, user_id, post_id)


def _owned_completed_workout_ids(user_id: int) -> sa.Select:
    return sa.select(training_session.c.id).where(
        training_session.c.user_id == user_id,
        training_session.c.ended_at.is_not(None),
    )


async def list_workout_options(
    session: AsyncSession, user_id: int, selected_session_id: int | None
) -> WorkoutOptions:
    eligible = _owned_completed_workout_ids(user_id).where(
        ~sa.exists().where(post.c.training_session_id == training_session.c.id)
    )
    recent = list(
        await session.scalars(
            eligible.order_by(
                training_session.c.ended_at.desc(), training_session.c.id.desc()
            ).limit(5)
        )
    )
    selected = selected_session_id
    if selected is not None and selected not in recent:
        selected = await session.scalar(eligible.where(training_session.c.id == selected))
    ids = set(recent)
    if selected is not None:
        ids.add(selected)
    summaries = await _workouts(session, ids)
    return WorkoutOptions(
        items=[summaries[session_id] for session_id in recent if session_id in summaries],
        selected=summaries.get(selected) if selected is not None else None,
    )


async def _require_shareable(
    session: AsyncSession, user_id: int, training_session_id: int, *, lock: bool
) -> None:
    query = _owned_completed_workout_ids(user_id).where(
        training_session.c.id == training_session_id
    )
    if lock:
        # Serializes concurrent shares of the same workout; the UNIQUE column is the backstop.
        query = query.with_for_update()
    if await session.scalar(query) is None:
        raise WorkoutUnavailable
    if await session.scalar(
        sa.select(post.c.id).where(post.c.training_session_id == training_session_id)
    ):
        raise WorkoutAlreadyShared


async def _require_jam(
    session: AsyncSession, user_id: int, training_session_id: int | None, jam_id: int | None
) -> None:
    """A post may name a Jam only when its workout is the author's workout for that Jam."""
    if jam_id is None:
        return
    linked = await session.scalar(
        sa.select(jam_participant.c.jam_id).where(
            jam_participant.c.jam_id == jam_id,
            jam_participant.c.user_id == user_id,
            jam_participant.c.training_session_id == training_session_id,
        )
    )
    if training_session_id is None or linked is None:
        raise JamMismatch


async def _upload_post_images(
    storage: BlobStorage | None, user_id: int, normalized: list[bytes]
) -> list[str]:
    names: list[str] = []
    if normalized:
        assert storage is not None
        try:
            for data in normalized:
                names.append(f"{blob_prefix(user_id)}{uuid4().hex}.webp")
                await storage.upload_post_media(names[-1], data)
        except STORAGE_ERRORS:
            await cleanup_media(storage, names, user_id)
            raise MediaStorageUnavailable from None
    return names


async def list_league_result_options(
    session: AsyncSession, user_id: int, selected_result_id: int | None
) -> LeagueResultOptions:
    eligible_base = (
        _league_result_base_query()
        .join(
            league_member,
            sa.and_(
                league_member.c.league_id == league_result.c.league_id,
                league_member.c.user_id == user_id,
            ),
        )
        .where(
            active_membership(),
            league_member.c.joined_at.is_not(None),
            league_member.c.joined_at < league_round.c.end_at,
            eligible_at_close(league_result.c.league_id, user_id, league_round.c.end_at),
        )
    )
    unshared_clause = ~sa.exists().where(
        post.c.user_id == user_id, post.c.league_result_id == league_result.c.id
    )
    recent_rows = (
        (
            await session.execute(
                eligible_base.where(unshared_clause)
                .order_by(league_round.c.end_at.desc(), league_result.c.id.desc())
                .limit(10)
            )
        )
        .mappings()
        .all()
    )
    items = [_build_league_result_summary(row, user_id) for row in recent_rows]
    selected: LeagueResultSummary | None = None
    selected_already_shared = False
    if selected_result_id is not None:
        selected = next((item for item in items if item.result_id == selected_result_id), None)
        if selected is None:
            row = (
                (
                    await session.execute(
                        eligible_base.where(league_result.c.id == selected_result_id)
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is not None:
                already_shared = await session.scalar(
                    sa.select(
                        sa.exists().where(
                            post.c.user_id == user_id,
                            post.c.league_result_id == selected_result_id,
                        )
                    )
                )
                if already_shared:
                    selected_already_shared = True
                else:
                    selected = _build_league_result_summary(row, user_id)
    return LeagueResultOptions(
        items=items, selected=selected, selected_already_shared=selected_already_shared
    )


async def _require_active_league_member(
    session: AsyncSession, user_id: int, league_id: int
) -> None:
    is_member = await session.scalar(
        sa.select(
            sa.exists().where(
                league_member.c.league_id == league_id,
                league_member.c.user_id == user_id,
                active_membership(),
            )
        )
    )
    if not is_member:
        raise LeagueUnavailable


async def _require_shareable_league_result(
    session: AsyncSession,
    user_id: int,
    league_result_id: int,
    league_id: int | None,
    post_type: PostType | None,
    *,
    lock: bool,
) -> tuple[int, PostType]:
    query = (
        sa.select(league_result.c.id, league_result.c.league_id, league_result.c.snapshot)
        .select_from(league_result)
        .join(league_round, league_round.c.id == league_result.c.round_id)
        .join(
            league_member,
            sa.and_(
                league_member.c.league_id == league_result.c.league_id,
                league_member.c.user_id == user_id,
            ),
        )
        .where(
            league_result.c.id == league_result_id,
            active_membership(),
            league_member.c.joined_at.is_not(None),
            league_member.c.joined_at < league_round.c.end_at,
            eligible_at_close(league_result.c.league_id, user_id, league_round.c.end_at),
        )
    )
    if lock:
        query = query.with_for_update(of=league_result)
    row = (await session.execute(query)).mappings().one_or_none()
    if row is None:
        raise LeagueResultUnavailable
    if league_id is not None and league_id != row["league_id"]:
        raise InvalidPostTarget
    if await session.scalar(
        sa.select(post.c.id).where(
            post.c.user_id == user_id, post.c.league_result_id == league_result_id
        )
    ):
        raise LeagueResultAlreadyShared
    snapshot = row["snapshot"]
    options = snapshot.get("penalty_options") or []
    idx = snapshot.get("selected_penalty_index")
    has_penalty = isinstance(idx, int) and 0 <= idx < len(options)
    losers = {int(uid) for uid in snapshot.get("loser_user_ids", []) if isinstance(uid, int)}
    if post_type is None:
        resolved_type = (
            PostType.LEAGUE_PENALTY
            if (has_penalty and user_id in losers)
            else PostType.LEAGUE_RESULT
        )
    elif post_type == PostType.LEAGUE_PENALTY:
        if not has_penalty:
            raise InvalidPostTarget
        resolved_type = PostType.LEAGUE_PENALTY
    elif post_type == PostType.LEAGUE_RESULT:
        resolved_type = PostType.LEAGUE_RESULT
    else:
        raise InvalidPostTarget
    return row["league_id"], resolved_type


async def _validate_post_target(
    session: AsyncSession,
    user_id: int,
    *,
    training_session_id: int | None,
    league_id: int | None,
    league_result_id: int | None,
    post_type: PostType | None,
    visibility: PostVisibility,
    lock: bool,
) -> tuple[int | None, PostType]:
    if training_session_id is not None and league_result_id is not None:
        raise InvalidPostTarget
    if training_session_id is not None:
        if post_type is not None:
            raise InvalidPostTarget
        await _require_shareable(session, user_id, training_session_id, lock=lock)
        if visibility == PostVisibility.LEAGUE:
            if league_id is None:
                raise InvalidPostTarget
            await _require_active_league_member(session, user_id, league_id)
            return league_id, PostType.SESSION
        if league_id is not None:
            raise InvalidPostTarget
        return None, PostType.SESSION
    if league_result_id is not None:
        return await _require_shareable_league_result(
            session, user_id, league_result_id, league_id, post_type, lock=lock
        )
    if post_type is not None:
        raise InvalidPostTarget
    if visibility == PostVisibility.LEAGUE:
        if league_id is None:
            raise InvalidPostTarget
        await _require_active_league_member(session, user_id, league_id)
        return league_id, PostType.GENERAL
    if league_id is not None:
        raise InvalidPostTarget
    return None, PostType.GENERAL


async def create_post(
    session: AsyncSession,
    user_id: int,
    storage: BlobStorage | None,
    *,
    caption: str,
    description: str,
    training_session_id: int | None,
    visibility: PostVisibility,
    images: Sequence[tuple[bytes, str | None]],
    jam_id: int | None = None,
    league_id: int | None = None,
    league_result_id: int | None = None,
    post_type: PostType | None = None,
    max_image_bytes: int = MAX_POST_IMAGE_BYTES,
) -> PostResponse:
    if (
        training_session_id is None
        and league_result_id is None
        and not (caption or description or images)
    ):
        raise EmptyPost
    if training_session_id is None and jam_id is not None:
        raise JamMismatch
    # Kinetix-041: collaborative Jam posts can only be public.
    if jam_id is not None and visibility != PostVisibility.PUBLIC:
        raise JamPostNotPublic
    normalized = [
        await asyncio.to_thread(normalize_post_image, *image, max_bytes=max_image_bytes)
        for image in images
    ]
    if normalized and storage is None:
        raise MediaStorageUnavailable
    # Fail fast before uploading; the insert transaction re-checks under a row lock.
    if (
        training_session_id is not None
        or league_result_id is not None
        or league_id is not None
        or visibility == PostVisibility.LEAGUE
        or post_type is not None
    ):
        try:
            await _validate_post_target(
                session,
                user_id,
                training_session_id=training_session_id,
                league_id=league_id,
                league_result_id=league_result_id,
                post_type=post_type,
                visibility=visibility,
                lock=False,
            )
            await _require_jam(session, user_id, training_session_id, jam_id)
            await session.commit()
        except BaseException:
            await session.rollback()
            raise
    names = await _upload_post_images(storage, user_id, normalized)
    try:
        effective_league_id, resolved_type = await _validate_post_target(
            session,
            user_id,
            training_session_id=training_session_id,
            league_id=league_id,
            league_result_id=league_result_id,
            post_type=post_type,
            visibility=visibility,
            lock=True,
        )
        post_id = await session.scalar(
            post.insert()
            .values(
                caption=caption,
                text=description,
                user_id=user_id,
                visibility=visibility,
                type=resolved_type,
                training_session_id=training_session_id,
                jam_id=jam_id,
                league_id=effective_league_id,
                league_result_id=league_result_id,
            )
            .returning(post.c.id)
        )
        if names:
            assert storage is not None
            await session.execute(
                file.insert(),
                [
                    {
                        "post_id": post_id,
                        "order": position,
                        "type": FileType.IMAGE,
                        "url": storage.post_media_blob_url(name),
                        "file_name": name,
                        "file_size": len(data),
                    }
                    for position, (name, data) in enumerate(zip(names, normalized, strict=True), 1)
                ],
            )
        result = await get_post(session, user_id, post_id)
        await session.commit()
        return result
    except IntegrityError:
        await session.rollback()
        await cleanup_media(storage, names, user_id)
        if league_result_id is not None:
            raise LeagueResultAlreadyShared from None
        raise WorkoutAlreadyShared from None
    except BaseException:
        await session.rollback()
        await cleanup_media(storage, names, user_id)
        raise


async def update_post(
    session: AsyncSession,
    user_id: int,
    post_id: int,
    *,
    caption: str | None,
    description: str | None,
) -> PostResponse:
    """Replace the author's caption and/or description; a post must keep some content."""
    try:
        if await _visible_owner(session, user_id, post_id, lock="update") != user_id:
            raise PostActionForbidden
        current = (
            await session.execute(
                sa.select(post.c.caption, post.c.text, post.c.training_session_id).where(
                    post.c.id == post_id
                )
            )
        ).one()
        caption = current.caption if caption is None else caption
        description = current.text if description is None else description
        if current.training_session_id is None and not (caption or description):
            has_media = await session.scalar(
                sa.select(sa.exists().where(file.c.post_id == post_id))
            )
            if not has_media:
                raise EmptyPost
        await session.execute(
            sa.update(post).where(post.c.id == post_id).values(caption=caption, text=description)
        )
        result = await get_post(session, user_id, post_id)
        await session.commit()
        return result
    except BaseException:
        await session.rollback()
        raise


async def delete_post(
    session: AsyncSession, user_id: int, post_id: int, storage: BlobStorage | None
) -> None:
    try:
        if await _visible_owner(session, user_id, post_id, lock="update") != user_id:
            raise PostActionForbidden
        names = list(
            await session.scalars(
                sa.delete(file).where(file.c.post_id == post_id).returning(file.c.file_name)
            )
        )
        await session.execute(sa.delete(post_like).where(post_like.c.post_id == post_id))
        await session.execute(sa.delete(post_comment).where(post_comment.c.post_id == post_id))
        await session.execute(sa.delete(post).where(post.c.id == post_id))
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    await cleanup_media(storage, names, user_id)


async def set_like(session: AsyncSession, user_id: int, post_id: int, liked: bool) -> LikeResponse:
    try:
        owner = await _visible_owner(session, user_id, post_id, lock="update")
        if liked:
            inserted = await session.execute(
                insert(post_like)
                .values(post_id=post_id, user_id=user_id)
                .on_conflict_do_nothing()
                .returning(post_like.c.user_id)
            )
            fresh = inserted.scalar_one_or_none() is not None
            previous = await session.scalar(
                sa.select(Notification.id)
                .where(
                    Notification.actor_id == user_id,
                    Notification.target_id == post_id,
                    Notification.kind == "post_like",
                    Notification.user_id == owner,
                )
                .limit(1)
            )
            if fresh and previous is None:
                await record_notification(session, owner, user_id, "post_like", post_id)
        else:
            await session.execute(
                sa.delete(post_like).where(
                    post_like.c.post_id == post_id, post_like.c.user_id == user_id
                )
            )
        count = await session.scalar(
            sa.select(sa.func.count()).select_from(post_like).where(post_like.c.post_id == post_id)
        )
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return LikeResponse(liked=liked, like_count=count or 0)


def _comment_query() -> sa.Select:
    return sa.select(
        post_comment, profiles.c.display_name, profiles.c.picture_blob_name
    ).select_from(post_comment.outerjoin(profiles, profiles.c.user_id == post_comment.c.user_id))


def _comment_response(row, user_id: int) -> CommentResponse:
    return CommentResponse(
        id=row["id"],
        post_id=row["post_id"],
        author=PostAuthor(
            id=row["user_id"],
            display_name=row["display_name"],
            has_picture=row["picture_blob_name"] is not None,
        ),
        comment=row["comment"],
        created_at=row["created_at"],
        is_mine=row["user_id"] == user_id,
    )


async def list_comments(
    session: AsyncSession, user_id: int, post_id: int, limit: int, after_id: int | None
) -> CommentPage:
    await _visible_owner(session, user_id, post_id)
    query = (
        _comment_query()
        .where(post_comment.c.post_id == post_id)
        .order_by(post_comment.c.id)
        .limit(limit + 1)
    )
    if after_id is not None:
        query = query.where(post_comment.c.id > after_id)
    rows = (await session.execute(query)).mappings().all()
    page = rows[:limit]
    return CommentPage(
        items=[_comment_response(row, user_id) for row in page],
        next_after_id=page[-1]["id"] if len(rows) > limit else None,
    )


async def create_comment(
    session: AsyncSession, user_id: int, post_id: int, text: str
) -> CommentResponse:
    try:
        owner = await _visible_owner(session, user_id, post_id, lock="share")
        await record_notification(session, owner, user_id, "post_comment", post_id, text)
        comment_id = await session.scalar(
            post_comment.insert()
            .values(post_id=post_id, user_id=user_id, comment=text)
            .returning(post_comment.c.id)
        )
        row = (
            (await session.execute(_comment_query().where(post_comment.c.id == comment_id)))
            .mappings()
            .one()
        )
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    return _comment_response(row, user_id)


async def delete_comment(
    session: AsyncSession, user_id: int, post_id: int, comment_id: int
) -> None:
    try:
        owner = await _visible_owner(session, user_id, post_id, lock="share")
        author = await session.scalar(
            sa.select(post_comment.c.user_id).where(
                post_comment.c.id == comment_id, post_comment.c.post_id == post_id
            )
        )
        if author is None:
            raise CommentNotFound
        # Comment authors and the post owner may remove a comment.
        if user_id not in (author, owner):
            raise PostActionForbidden
        await session.execute(sa.delete(post_comment).where(post_comment.c.id == comment_id))
        await session.commit()
    except BaseException:
        await session.rollback()
        raise


async def read_media(
    session: AsyncSession, user_id: int, post_id: int, file_id: int, storage: BlobStorage | None
) -> bytes:
    try:
        await _visible_owner(session, user_id, post_id)
        name = await session.scalar(
            sa.select(file.c.file_name).where(file.c.id == file_id, file.c.post_id == post_id)
        )
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    if name is None:
        raise MediaMissing
    if storage is None:
        raise MediaStorageUnavailable
    try:
        return await storage.read_post_media(name)
    except ResourceNotFoundError:
        raise MediaMissing from None
    except STORAGE_ERRORS:
        raise MediaStorageUnavailable from None
