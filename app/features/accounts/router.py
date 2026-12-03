from fastapi import APIRouter, HTTPException, Request, UploadFile
from fastapi.responses import Response

from app.core.auth.dependencies import CurrentUser
from app.core.storage.azure import AzureStorage
from app.db.session import DatabaseSession
from app.features.accounts import pictures
from app.features.accounts.errors import (
    InvalidPicture,
    PictureMissing,
    PictureStorageUnavailable,
    PictureTooLarge,
    UnsupportedPicture,
)
from app.features.accounts.schemas import AccountResponse, ProfilePatch
from app.features.accounts.service import AccountDenied, read_account, update_profile

auth_router = APIRouter(prefix="/auth", tags=["accounts"])

router = APIRouter(prefix="/me", tags=["accounts"])

ACCOUNT_ACCESS_DENIED = "Account access denied"


@auth_router.get("/me", responses={403: {"description": ACCOUNT_ACCESS_DENIED}})
@router.get("", responses={403: {"description": ACCOUNT_ACCESS_DENIED}})
async def get_me(user: CurrentUser, session: DatabaseSession) -> AccountResponse:
    try:
        return await read_account(session, user.id)
    except AccountDenied:
        raise HTTPException(403, ACCOUNT_ACCESS_DENIED) from None


@router.patch("/profile", responses={403: {"description": ACCOUNT_ACCESS_DENIED}})
async def patch_profile(
    changes: ProfilePatch, user: CurrentUser, session: DatabaseSession, request: Request
) -> AccountResponse:
    try:
        return await update_profile(session, user.id, changes, request.app.state.blob_storage)
    except AccountDenied:
        raise HTTPException(403, ACCOUNT_ACCESS_DENIED) from None


@router.post(
    "/profile/picture",
    responses={
        403: {"description": ACCOUNT_ACCESS_DENIED},
        413: {"description": "Profile picture exceeds configured size limit"},
        415: {"description": pictures.UNSUPPORTED_PICTURE_DETAIL},
        422: {"description": "Use a valid image with at most 16 million pixels"},
        503: {"description": "Profile picture storage is unavailable"},
    },
)
async def post_profile_picture(
    user: CurrentUser,
    session: DatabaseSession,
    storage: AzureStorage,
    request: Request,
    file: UploadFile,
) -> AccountResponse:
    max_mb = pictures.max_image_upload_mb(request)
    max_bytes = pictures.max_image_upload_bytes(request)
    try:
        data = await file.read(max_bytes + 1)
        return await pictures.upload_picture(
            session, user.id, storage, data, file.content_type, max_bytes=max_bytes
        )
    except AccountDenied:
        raise HTTPException(403, ACCOUNT_ACCESS_DENIED) from None
    except PictureTooLarge:
        raise HTTPException(413, f"Profile picture exceeds {max_mb} MiB limit") from None
    except UnsupportedPicture:
        raise HTTPException(415, pictures.UNSUPPORTED_PICTURE_DETAIL) from None
    except InvalidPicture:
        raise HTTPException(422, "Use a valid image with at most 16 million pixels") from None
    except PictureStorageUnavailable:
        raise HTTPException(503, "Profile picture storage is unavailable") from None
    finally:
        await file.close()


@router.get(
    "/profile/picture",
    responses={
        403: {"description": ACCOUNT_ACCESS_DENIED},
        404: {"description": "No profile picture uploaded"},
        503: {"description": "Profile picture storage is unavailable"},
    },
)
async def get_profile_picture(
    user: CurrentUser, session: DatabaseSession, storage: AzureStorage
) -> Response:
    try:
        data = await pictures.read_picture(session, user.id, storage)
        return Response(
            data,
            media_type=pictures.picture_media_type(data),
            headers={"Cache-Control": "private, no-store"},
        )
    except AccountDenied:
        raise HTTPException(403, ACCOUNT_ACCESS_DENIED) from None
    except PictureMissing:
        raise HTTPException(404, "No profile picture uploaded") from None
    except PictureStorageUnavailable:
        raise HTTPException(503, "Profile picture storage is unavailable") from None


@router.delete("/profile/picture", responses={403: {"description": ACCOUNT_ACCESS_DENIED}})
async def delete_profile_picture(
    user: CurrentUser, session: DatabaseSession, request: Request
) -> AccountResponse:
    try:
        return await pictures.remove_picture(session, user.id, request.app.state.blob_storage)
    except AccountDenied:
        raise HTTPException(403, ACCOUNT_ACCESS_DENIED) from None
