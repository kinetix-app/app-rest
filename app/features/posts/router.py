"""Workout posts feed, likes, comments and authenticated image delivery."""

from typing import Annotated, Literal

from fastapi import APIRouter, File, Form, HTTPException, Path, Query, Request, UploadFile
from fastapi.responses import Response

from app.core.auth.dependencies import CurrentUser
from app.db.session import DatabaseSession
from app.features.accounts import pictures
from app.features.accounts.errors import InvalidPicture, PictureTooLarge, UnsupportedPicture
from app.features.notifications.friend_push import deliver_friend_events
from app.features.posts import service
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
from app.features.posts.media import MAX_POST_IMAGES
from app.features.posts.models import PostType, PostVisibility
from app.features.posts.schemas import (
    MAX_POST_CAPTION,
    MAX_POST_DESCRIPTION,
    CollaboratorWorkouts,
    CommentCreate,
    CommentPage,
    CommentResponse,
    LeagueResultOptions,
    LikeResponse,
    PostPage,
    PostResponse,
    PostUpdate,
    WorkoutDetail,
    WorkoutOptions,
    WorkoutTemplate,
)

router = APIRouter(prefix="/posts", tags=["posts"])
ResourceId = Annotated[int, Path(gt=0, le=2**63 - 1)]
Cursor = Annotated[int | None, Query(gt=0, le=2**63 - 1)]
POST_NOT_FOUND = "Post not found"
NOT_FOUND = {404: {"description": POST_NOT_FOUND}}
STORAGE_UNAVAILABLE = "Post image storage is unavailable"
TOO_MANY_IMAGES = f"Attach at most {MAX_POST_IMAGES} images"


@router.get("")
async def get_feed(
    user: CurrentUser,
    session: DatabaseSession,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    before_id: Cursor = None,
    scope: Literal["everyone", "friends"] = "everyone",
) -> PostPage:
    return await service.list_feed(session, user.id, limit, before_id, scope)


@router.post(
    "",
    status_code=201,
    responses={
        409: {"description": "This workout or league result has already been shared"},
        413: {"description": "Each image must be at most 5 MiB (25 MiB per upload)"},
        415: {"description": "Use JPEG, PNG or WebP images"},
        422: {"description": "Empty post, invalid fields or inaccessible workout or league result"},
        503: {"description": STORAGE_UNAVAILABLE},
    },
)
async def post_post(
    user: CurrentUser,
    session: DatabaseSession,
    request: Request,
    training_session_id: Annotated[int | None, Form(gt=0, le=2**63 - 1)] = None,
    league_id: Annotated[int | None, Form(gt=0, le=2**63 - 1)] = None,
    league_result_id: Annotated[int | None, Form(gt=0, le=2**63 - 1)] = None,
    post_type: Annotated[Literal["LEAGUE_RESULT", "LEAGUE_PENALTY"] | None, Form()] = None,
    caption: Annotated[str, Form(max_length=MAX_POST_CAPTION)] = "",
    description: Annotated[str | None, Form(max_length=MAX_POST_DESCRIPTION)] = None,
    text: Annotated[str, Form(max_length=MAX_POST_DESCRIPTION, deprecated=True)] = "",
    visibility: Annotated[Literal["PUBLIC", "FRIENDS", "PRIVATE", "LEAGUE"], Form()] = "PUBLIC",
    files: Annotated[list[UploadFile] | None, File()] = None,
    jam_id: Annotated[int | None, Form(gt=0, le=2**63 - 1)] = None,
) -> PostResponse:
    uploads = files or []
    try:
        max_mb = pictures.max_image_upload_mb(request)
        max_bytes = pictures.max_image_upload_bytes(request)
        if len(uploads) > MAX_POST_IMAGES:
            raise HTTPException(422, TOO_MANY_IMAGES)
        if description is None and text and "description" not in await request.form():
            description = text
        images = [(await upload.read(max_bytes + 1), upload.content_type) for upload in uploads]
        return await service.create_post(
            session,
            user.id,
            request.app.state.blob_storage,
            caption=caption.strip(),
            description=(description or "").strip(),
            training_session_id=training_session_id,
            league_id=league_id,
            league_result_id=league_result_id,
            post_type=PostType(post_type) if post_type is not None else None,
            visibility=PostVisibility(visibility),
            images=images,
            jam_id=jam_id,
            max_image_bytes=max_bytes,
        )
    except EmptyPost:
        raise HTTPException(422, "Add a caption, description, photo or workout") from None
    except WorkoutUnavailable:
        raise HTTPException(422, "Share one of your completed workouts") from None
    except JamMismatch:
        raise HTTPException(422, "This workout was not done in that Jam") from None
    except JamPostNotPublic:
        raise HTTPException(422, "Jam posts are always public") from None
    except WorkoutAlreadyShared:
        raise HTTPException(409, "This workout has already been shared") from None
    except LeagueUnavailable:
        raise HTTPException(422, "Share to one of your active leagues") from None
    except LeagueResultUnavailable:
        raise HTTPException(422, "Share one of your eligible league round results") from None
    except LeagueResultAlreadyShared:
        raise HTTPException(409, "You have already shared this league result") from None
    except InvalidPostTarget:
        raise HTTPException(422, "Invalid post target, type or visibility") from None
    except PictureTooLarge:
        raise HTTPException(413, f"Each image must be at most {max_mb} MiB") from None
    except UnsupportedPicture:
        raise HTTPException(415, pictures.UNSUPPORTED_PICTURE_DETAIL) from None
    except InvalidPicture:
        raise HTTPException(422, "Use valid images with at most 64 million pixels") from None
    except MediaStorageUnavailable:
        raise HTTPException(503, STORAGE_UNAVAILABLE) from None
    finally:
        for upload in uploads:
            await upload.close()


@router.get("/workout-options")
async def get_workout_options(
    user: CurrentUser, session: DatabaseSession, selected_session_id: Cursor = None
) -> WorkoutOptions:
    return await service.list_workout_options(session, user.id, selected_session_id)


@router.get("/league-result-options")
async def get_league_result_options(
    user: CurrentUser, session: DatabaseSession, selected_result_id: Cursor = None
) -> LeagueResultOptions:
    return await service.list_league_result_options(session, user.id, selected_result_id)


@router.get("/{post_id}", responses=NOT_FOUND)
async def get_post(
    post_id: ResourceId, user: CurrentUser, session: DatabaseSession
) -> PostResponse:
    try:
        return await service.get_post(session, user.id, post_id)
    except PostNotFound:
        raise HTTPException(404, POST_NOT_FOUND) from None


@router.get(
    "/{post_id}/workout",
    responses={404: {"description": "Post not found or it does not share a workout"}},
)
async def get_post_workout(
    post_id: ResourceId, user: CurrentUser, session: DatabaseSession
) -> WorkoutDetail:
    """Exercises and sets of the shared workout, visible to whoever can see the post."""
    try:
        return await service.get_post_workout(session, user.id, post_id)
    except PostNotFound:
        raise HTTPException(404, "Post not found or it does not share a workout") from None


@router.get(
    "/{post_id}/collaborator-workouts",
    responses={404: {"description": "Post not found or it is not a collaborative Jam post"}},
)
async def get_collaborator_workouts(
    post_id: ResourceId, user: CurrentUser, session: DatabaseSession
) -> CollaboratorWorkouts:
    """Each participant's own workout in a collaborative Jam post, author first."""
    try:
        return await service.get_collaborator_workouts(session, user.id, post_id)
    except PostNotFound:
        raise HTTPException(404, "Post not found or it is not a collaborative Jam post") from None


@router.get(
    "/{post_id}/workout-template",
    responses=NOT_FOUND,
)
async def get_workout_template(
    post_id: ResourceId, user: CurrentUser, session: DatabaseSession
) -> WorkoutTemplate:
    """Return the exercises a viewer can use to start a new workout."""
    try:
        return await service.get_workout_template(session, user.id, post_id)
    except PostNotFound:
        raise HTTPException(404, POST_NOT_FOUND) from None


@router.patch(
    "/{post_id}",
    responses={
        404: {"description": POST_NOT_FOUND},
        403: {"description": "Only the author can edit a post"},
        422: {"description": "Empty post or invalid fields"},
    },
)
async def patch_post(
    post_id: ResourceId, data: PostUpdate, user: CurrentUser, session: DatabaseSession
) -> PostResponse:
    """Edit the caption and/or description of one of the caller's posts."""
    try:
        return await service.update_post(
            session, user.id, post_id, caption=data.caption, description=data.description
        )
    except PostNotFound:
        raise HTTPException(404, POST_NOT_FOUND) from None
    except PostActionForbidden:
        raise HTTPException(403, "Only the author can edit a post") from None
    except EmptyPost:
        raise HTTPException(422, "Add a caption, description, photo or workout") from None


@router.post(
    "/{post_id}/workout-template/save-exercises",
    responses=NOT_FOUND,
)
async def save_workout_template_exercises(
    post_id: ResourceId, user: CurrentUser, session: DatabaseSession
) -> WorkoutTemplate:
    """Save custom exercises from a shared workout so the viewer can reuse them."""
    try:
        return await service.save_workout_template_exercises(session, user.id, post_id)
    except PostNotFound:
        raise HTTPException(404, POST_NOT_FOUND) from None


@router.delete(
    "/{post_id}",
    status_code=204,
    responses={
        404: {"description": POST_NOT_FOUND},
        403: {"description": "Only the author can delete a post"},
    },
)
async def delete_post(
    post_id: ResourceId, user: CurrentUser, session: DatabaseSession, request: Request
) -> Response:
    try:
        await service.delete_post(session, user.id, post_id, request.app.state.blob_storage)
        return Response(status_code=204)
    except PostNotFound:
        raise HTTPException(404, POST_NOT_FOUND) from None
    except PostActionForbidden:
        raise HTTPException(403, "Only the author can delete a post") from None


@router.put("/{post_id}/like", responses=NOT_FOUND)
async def put_like(
    post_id: ResourceId, user: CurrentUser, session: DatabaseSession, request: Request
) -> LikeResponse:
    try:
        result = await service.set_like(session, user.id, post_id, True)
        await deliver_friend_events(session, request)
        return result
    except PostNotFound:
        raise HTTPException(404, POST_NOT_FOUND) from None


@router.delete("/{post_id}/like", responses=NOT_FOUND)
async def delete_like(
    post_id: ResourceId, user: CurrentUser, session: DatabaseSession
) -> LikeResponse:
    try:
        return await service.set_like(session, user.id, post_id, False)
    except PostNotFound:
        raise HTTPException(404, POST_NOT_FOUND) from None


@router.get("/{post_id}/comments", responses=NOT_FOUND)
async def get_comments(
    post_id: ResourceId,
    user: CurrentUser,
    session: DatabaseSession,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    after_id: Cursor = None,
) -> CommentPage:
    try:
        return await service.list_comments(session, user.id, post_id, limit, after_id)
    except PostNotFound:
        raise HTTPException(404, POST_NOT_FOUND) from None


@router.post("/{post_id}/comments", status_code=201, responses=NOT_FOUND)
async def post_comment(
    post_id: ResourceId,
    data: CommentCreate,
    user: CurrentUser,
    session: DatabaseSession,
    request: Request,
) -> CommentResponse:
    try:
        result = await service.create_comment(session, user.id, post_id, data.comment)
        await deliver_friend_events(session, request)
        return result
    except PostNotFound:
        raise HTTPException(404, POST_NOT_FOUND) from None


@router.delete(
    "/{post_id}/comments/{comment_id}",
    status_code=204,
    responses={
        404: {"description": "Post or comment not found"},
        403: {"description": "Only the comment author or post author can delete a comment"},
    },
)
async def delete_comment(
    post_id: ResourceId, comment_id: ResourceId, user: CurrentUser, session: DatabaseSession
) -> Response:
    try:
        await service.delete_comment(session, user.id, post_id, comment_id)
        return Response(status_code=204)
    except PostNotFound:
        raise HTTPException(404, POST_NOT_FOUND) from None
    except CommentNotFound:
        raise HTTPException(404, "Comment not found") from None
    except PostActionForbidden:
        raise HTTPException(
            403, "Only the comment author or post author can delete a comment"
        ) from None


@router.get(
    "/{post_id}/media/{file_id}",
    responses={
        404: {"description": "Post or image not found"},
        503: {"description": STORAGE_UNAVAILABLE},
    },
)
async def get_media(
    post_id: ResourceId,
    file_id: ResourceId,
    user: CurrentUser,
    session: DatabaseSession,
    request: Request,
) -> Response:
    try:
        data = await service.read_media(
            session, user.id, post_id, file_id, request.app.state.blob_storage
        )
    except PostNotFound:
        raise HTTPException(404, POST_NOT_FOUND) from None
    except MediaMissing:
        raise HTTPException(404, "Image not found") from None
    except MediaStorageUnavailable:
        raise HTTPException(503, STORAGE_UNAVAILABLE) from None
    # Blob names are never reused, so a viewer may cache an image briefly.
    return Response(
        data,
        media_type=pictures.picture_media_type(data),
        headers={"Cache-Control": "private, max-age=3600"},
    )
