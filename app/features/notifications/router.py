from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Request, status

from app.core.auth.dependencies import CurrentUser
from app.db.session import DatabaseSession
from app.features.notifications.schemas import (
    INSTALLATION_ID_PATTERN,
    PushDeliverySummary,
    PushDeviceResponse,
    PushDeviceUpsert,
    PushTestRequest,
)
from app.features.notifications.sender import PushMessage, PushProviderNotConfigured
from app.features.notifications.service import (
    list_push_devices,
    register_push_device,
    send_notification_to_user,
    unregister_push_device,
)

router = APIRouter(prefix="/me/push-devices", tags=["notifications"])

InstallationIdParam = Annotated[str, Path(pattern=INSTALLATION_ID_PATTERN)]


@router.get("")
async def get_my_push_devices(
    user: CurrentUser, session: DatabaseSession
) -> list[PushDeviceResponse]:
    return await list_push_devices(session, user.id)


@router.put("/{installation_id}")
async def put_my_push_device(
    installation_id: InstallationIdParam,
    payload: PushDeviceUpsert,
    user: CurrentUser,
    session: DatabaseSession,
) -> PushDeviceResponse:
    return await register_push_device(session, user.id, installation_id, payload)


@router.delete("/{installation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_my_push_device(
    installation_id: InstallationIdParam,
    user: CurrentUser,
    session: DatabaseSession,
) -> None:
    await unregister_push_device(session, user.id, installation_id)


@router.post(
    "/test",
    responses={
        503: {"description": "Push notification provider is not configured"},
    },
)
async def post_test_push_notification(
    user: CurrentUser,
    session: DatabaseSession,
    request: Request,
    payload: PushTestRequest | None = None,
) -> PushDeliverySummary:
    # Ensure a newly resolved account transaction is committed before opening independent sessions.
    await session.commit()
    spec = payload if payload is not None else PushTestRequest()
    try:
        return await send_notification_to_user(
            request.app.state.session_factory,
            request.app.state.push_sender,
            user.id,
            PushMessage(title=spec.title, body=spec.body, data=spec.data),
            require_configured_providers=True,
        )
    except PushProviderNotConfigured:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Push notification provider is not configured",
        ) from None
