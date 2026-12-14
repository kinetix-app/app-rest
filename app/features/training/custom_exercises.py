"""Owned custom exercise creation, updates, retirement and private image storage."""

import asyncio
from datetime import UTC, datetime
from json import JSONDecodeError
from uuid import uuid4

import sqlalchemy as sa
from azure.core.exceptions import AzureError, ResourceNotFoundError
from fastapi import HTTPException
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import Request

from app.core.storage.azure import BlobStorage
from app.features.accounts.errors import PictureMissing, PictureStorageUnavailable
from app.features.accounts.pictures import MAX_PICTURE_BYTES, normalize_picture
from app.features.training.creation import JSON_MEDIA_TYPE, _MultipartFormRequest
from app.features.training.drafts import lock_account
from app.features.training.errors import ExerciseInUse, TrainingNotFound
from app.features.training.models import (
    exercise,
    exercise_bookmark,
    routine,
    routine_exercise,
    saved_custom_exercise,
    session_draft,
    session_exercise,
)
from app.features.training.schemas import (
    CustomExerciseCreate,
    CustomExercisePatch,
    ExerciseResponse,
)
from app.features.training.service import accessible_exercise, get_exercise

_STORAGE_ERRORS = (AzureError, TimeoutError, OSError, ValueError)
MAX_EXERCISE_CONTENT_BYTES = 1 * 1024 * 1024
CONTENT_TOO_LARGE_DETAIL = "Exercise content exceeds 1 MiB limit"


def _prefix(user_id: int, exercise_id: int) -> str:
    return f"exercises/{user_id}/{exercise_id}/"


async def _cleanup(storage: BlobStorage | None, name: str | None, prefix: str) -> None:
    if storage is None or name is None or not name.startswith(prefix):
        return
    try:
        await storage.delete_profile_picture(name)
    except _STORAGE_ERRORS:
        pass


def _inline_schema(schema_cls: type[BaseModel]) -> dict:
    schema = schema_cls.model_json_schema()
    definitions = schema.pop("$defs", {})

    def inline(value):
        if isinstance(value, dict):
            if "$ref" in value:
                return inline(definitions[value["$ref"].rsplit("/", 1)[-1]])
            return {key: inline(item) for key, item in value.items()}
        if isinstance(value, list):
            return [inline(item) for item in value]
        return value

    return inline(schema)


def request_body_schema(schema_cls: type[BaseModel], *, require_content: bool = True) -> dict:
    content_schema = _inline_schema(schema_cls)
    multipart_schema: dict = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "content": {
                "type": "string",
                "description": "JSON-encoded exercise content; maximum 1 MiB UTF-8.",
                "contentMediaType": JSON_MEDIA_TYPE,
                "contentSchema": content_schema,
            },
            "file": {"type": "string", "format": "binary"},
        },
    }
    if require_content:
        multipart_schema["required"] = ["content"]
    return {
        "required": True,
        "content": {
            "multipart/form-data": {"schema": multipart_schema},
            JSON_MEDIA_TYPE: {"schema": content_schema},
        },
    }


async def _parse_multipart[ModelT: BaseModel](
    request: _MultipartFormRequest,
    schema_cls: type[ModelT],
    *,
    require_content: bool,
) -> tuple[ModelT, UploadFile | None]:
    try:
        form = await request.form(
            max_files=1, max_fields=2, max_part_size=MAX_EXERCISE_CONTENT_BYTES
        )
    except StarletteHTTPException as error:
        if "Part exceeded maximum size" in str(error.detail):
            raise HTTPException(413, CONTENT_TOO_LARGE_DETAIL) from None
        raise HTTPException(422, "Invalid multipart exercise content") from None
    content_values = form.getlist("content")
    file_values = form.getlist("file")
    if len(content_values) > 1 or len(file_values) > 1:
        raise HTTPException(422, "Supply at most one content field and one image file")
    if require_content and len(content_values) != 1:
        raise HTTPException(422, "Supply one content field and at most one image file")
    if set(form) - {"content", "file"}:
        raise HTTPException(422, "Supply exercise content and optional file only")
    content = form.get("content")
    file = form.get("file")
    if content is not None and not isinstance(content, str):
        raise HTTPException(422, "Supply JSON content and an optional image file")
    if file is not None and not isinstance(file, UploadFile):
        raise HTTPException(422, "Supply JSON content and an optional image file")
    if content is None:
        return schema_cls.model_validate({}), file
    if len(content.encode("utf-8")) > MAX_EXERCISE_CONTENT_BYTES:
        raise HTTPException(413, CONTENT_TOO_LARGE_DETAIL)
    return schema_cls.model_validate_json(content), file


async def _parse_payload[ModelT: BaseModel](
    request: Request, schema_cls: type[ModelT], *, require_content: bool
) -> tuple[ModelT, UploadFile | None]:
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    try:
        if media_type == "multipart/form-data":
            return await _parse_multipart(request, schema_cls, require_content=require_content)
        if media_type == JSON_MEDIA_TYPE:
            body = await request.body()
            if len(body) > MAX_EXERCISE_CONTENT_BYTES:
                raise HTTPException(413, CONTENT_TOO_LARGE_DETAIL)
            return schema_cls.model_validate_json(body), None
        raise HTTPException(415, "Use multipart/form-data or application/json")
    except (ValidationError, JSONDecodeError) as error:
        errors = error.errors() if isinstance(error, ValidationError) else [{"msg": "Invalid JSON"}]
        raise RequestValidationError(errors) from None


async def parse_create(request: Request) -> tuple[CustomExerciseCreate, UploadFile | None]:
    return await _parse_payload(request, CustomExerciseCreate, require_content=True)


async def parse_patch(request: Request) -> tuple[CustomExercisePatch, UploadFile | None]:
    data, file = await _parse_payload(request, CustomExercisePatch, require_content=False)
    has_fields = bool(data.model_fields_set - {"remove_picture"})
    if not has_fields and not data.remove_picture and file is None:
        raise RequestValidationError([{"msg": "Supply at least one field or image to update"}])
    return data, file


async def _owned_exercise_row(
    session: AsyncSession, user_id: int, exercise_id: int, *, for_update: bool = False
):
    query = sa.select(
        exercise.c.id,
        exercise.c.activity_type,
        exercise.c.picture_blob_name,
        exercise.c.deleted_at,
    ).where(
        exercise.c.id == exercise_id,
        exercise.c.user_id == user_id,
        exercise.c.deleted_at.is_(None),
    )
    if for_update:
        query = query.with_for_update()
    return (await session.execute(query)).mappings().first()


async def _is_in_active_draft(session: AsyncSession, user_id: int, exercise_id: int) -> bool:
    snapshots = await session.scalars(
        sa.select(session_draft.c.snapshot).where(
            session_draft.c.user_id == user_id,
            session_draft.c.completed_session_id.is_(None),
        )
    )
    for snapshot in snapshots:
        if not isinstance(snapshot, dict):
            continue
        items = snapshot.get("exercises")
        if isinstance(items, list) and any(
            isinstance(item, dict) and item.get("exercise_id") == exercise_id for item in items
        ):
            return True
    return False


async def _is_in_use(
    session: AsyncSession, user_id: int, exercise_id: int, *, include_sessions: bool
) -> bool:
    if await _is_in_active_draft(session, user_id, exercise_id):
        return True
    in_routine = await session.scalar(
        sa.select(routine_exercise.c.id)
        .join(routine, routine.c.id == routine_exercise.c.routine_id)
        .where(
            routine.c.user_id == user_id,
            routine.c.deleted_at.is_(None),
            routine_exercise.c.exercise_id == exercise_id,
        )
        .limit(1)
    )
    if in_routine is not None:
        return True
    if not include_sessions:
        return False
    in_session = await session.scalar(
        sa.select(session_exercise.c.id)
        .where(session_exercise.c.exercise_id == exercise_id)
        .limit(1)
    )
    return in_session is not None


async def _insert_custom_exercise(
    session: AsyncSession,
    user_id: int,
    data: CustomExerciseCreate,
    *,
    reserved_id: int | None = None,
    picture_blob_name: str | None = None,
) -> ExerciseResponse:
    try:
        values = {
            "user_id": user_id,
            "name": data.name,
            "overview": data.overview,
            "activity_type": data.activity_type,
            "body_parts": data.body_parts or None,
            "source": "manual",
            "picture_blob_name": picture_blob_name,
        }
        if reserved_id is not None:
            values["id"] = reserved_id
        exercise_id = await session.scalar(
            exercise.insert().values(**values).returning(exercise.c.id)
        )
        response = await get_exercise(session, user_id, exercise_id)
        await session.commit()
        return response
    except BaseException:
        await session.rollback()
        raise


async def create_custom_exercise(
    session: AsyncSession,
    user_id: int,
    data: CustomExerciseCreate,
    storage: BlobStorage | None,
    image: bytes | None = None,
    content_type: str | None = None,
    *,
    max_bytes: int = MAX_PICTURE_BYTES,
) -> ExerciseResponse:
    if image is None:
        return await _insert_custom_exercise(session, user_id, data)
    normalized = await asyncio.to_thread(
        normalize_picture, image, content_type, max_bytes=max_bytes
    )
    if storage is None:
        raise PictureStorageUnavailable
    try:
        exercise_id = await session.scalar(
            sa.select(sa.func.nextval(sa.func.pg_get_serial_sequence("exercise", "id")))
        )
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    prefix = _prefix(user_id, exercise_id)
    blob_name = f"{prefix}{uuid4().hex}.webp"
    try:
        await storage.upload_profile_picture(blob_name, normalized)
    except _STORAGE_ERRORS:
        await _cleanup(storage, blob_name, prefix)
        raise PictureStorageUnavailable from None
    try:
        return await _insert_custom_exercise(
            session, user_id, data, reserved_id=exercise_id, picture_blob_name=blob_name
        )
    except BaseException:
        await _cleanup(storage, blob_name, prefix)
        raise


def _build_update_values(data: CustomExercisePatch, new_blob_name: str | None) -> dict[str, object]:
    values: dict[str, object] = {}
    if data.name is not None:
        values["name"] = data.name
    if "overview" in data.model_fields_set:
        values["overview"] = data.overview
    if data.activity_type is not None:
        values["activity_type"] = data.activity_type
    if "body_parts" in data.model_fields_set:
        values["body_parts"] = data.body_parts or None
    if new_blob_name is not None:
        values["picture_blob_name"] = new_blob_name
    elif data.remove_picture:
        values["picture_blob_name"] = None
    return values


async def update_custom_exercise(
    session: AsyncSession,
    user_id: int,
    exercise_id: int,
    data: CustomExercisePatch,
    storage: BlobStorage | None,
    image: bytes | None = None,
    content_type: str | None = None,
    *,
    max_bytes: int = MAX_PICTURE_BYTES,
) -> ExerciseResponse:
    try:
        existing = await _owned_exercise_row(session, user_id, exercise_id)
        if existing is None:
            raise TrainingNotFound
        if (
            data.activity_type is not None
            and data.activity_type != existing["activity_type"]
            and await _is_in_use(session, user_id, exercise_id, include_sessions=True)
        ):
            raise ExerciseInUse
        await session.commit()
    except BaseException:
        await session.rollback()
        raise

    prefix = _prefix(user_id, exercise_id)
    new_blob_name: str | None = None
    if image is not None:
        if storage is None:
            raise PictureStorageUnavailable
        normalized = await asyncio.to_thread(
            normalize_picture, image, content_type, max_bytes=max_bytes
        )
        new_blob_name = f"{prefix}{uuid4().hex}.webp"
        try:
            await storage.upload_profile_picture(new_blob_name, normalized)
        except _STORAGE_ERRORS:
            await _cleanup(storage, new_blob_name, prefix)
            raise PictureStorageUnavailable from None

    previous_blob_name: str | None = None
    try:
        locked = await _owned_exercise_row(session, user_id, exercise_id, for_update=True)
        if locked is None:
            raise TrainingNotFound
        if (
            data.activity_type is not None
            and data.activity_type != locked["activity_type"]
            and await _is_in_use(session, user_id, exercise_id, include_sessions=True)
        ):
            raise ExerciseInUse
        previous_blob_name = locked["picture_blob_name"]
        values = _build_update_values(data, new_blob_name)
        if values:
            await session.execute(
                sa.update(exercise).where(exercise.c.id == exercise_id).values(**values)
            )
        response = await get_exercise(session, user_id, exercise_id)
        await session.commit()
    except BaseException:
        await session.rollback()
        await _cleanup(storage, new_blob_name, prefix)
        raise

    if new_blob_name is not None or data.remove_picture:
        await _cleanup(storage, previous_blob_name, prefix)
    return response


async def delete_custom_exercise(
    session: AsyncSession, user_id: int, exercise_id: int, storage: BlobStorage | None
) -> None:
    previous_blob_name: str | None = None
    try:
        await lock_account(session, user_id)
        row = (
            await session.execute(
                sa.select(exercise.c.deleted_at, exercise.c.picture_blob_name)
                .where(exercise.c.id == exercise_id, exercise.c.user_id == user_id)
                .with_for_update()
            )
        ).first()
        if row is None:
            raise TrainingNotFound
        if row.deleted_at is not None:
            await session.commit()
            return
        if await _is_in_use(session, user_id, exercise_id, include_sessions=False):
            raise ExerciseInUse
        previous_blob_name = row.picture_blob_name
        await session.execute(
            sa.update(exercise)
            .where(exercise.c.id == exercise_id)
            .values(deleted_at=datetime.now(UTC), picture_blob_name=None)
        )
        await session.execute(
            sa.delete(exercise_bookmark).where(exercise_bookmark.c.exercise_id == exercise_id)
        )
        await session.execute(
            sa.delete(saved_custom_exercise).where(
                saved_custom_exercise.c.exercise_id == exercise_id
            )
        )
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    await _cleanup(storage, previous_blob_name, _prefix(user_id, exercise_id))


async def read_exercise_picture(
    session: AsyncSession, user_id: int, exercise_id: int, storage: BlobStorage | None
) -> bytes:
    try:
        row = (
            (
                await session.execute(
                    sa.select(exercise.c.user_id, exercise.c.picture_blob_name).where(
                        exercise.c.id == exercise_id,
                        accessible_exercise(user_id),
                    )
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            raise TrainingNotFound
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
    owner_id = row["user_id"]
    blob_name = row["picture_blob_name"]
    if (
        owner_id is None
        or blob_name is None
        or not blob_name.startswith(_prefix(owner_id, exercise_id))
    ):
        raise PictureMissing
    if storage is None:
        raise PictureStorageUnavailable
    try:
        return await storage.read_profile_picture(blob_name)
    except ResourceNotFoundError:
        raise PictureMissing from None
    except _STORAGE_ERRORS:
        raise PictureStorageUnavailable from None
