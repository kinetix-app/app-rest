from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.core.auth.dependencies import CurrentUser
from app.db.session import DatabaseSession
from app.features.subscriptions.schemas import (
    FormCheckConsumeRequest,
    FormCheckConsumeResponse,
    SubscriptionResponse,
    TourUpdateRequest,
)
from app.features.subscriptions.service import (
    Clock,
    FormCheckLimitReachedError,
    SubscriptionConflictError,
    activate_premium,
    cancel_premium,
    consume_form_check,
    get_subscription,
    restore_premium,
    update_tour_status,
    utc_now,
)

router = APIRouter(prefix="/me", tags=["subscriptions"])


def get_clock(request: Request) -> Clock:
    return getattr(request.app.state, "clock", utc_now)


ClockDep = Annotated[Clock, Depends(get_clock)]


@router.get("/subscription")
async def read_my_subscription(
    user: CurrentUser,
    session: DatabaseSession,
    request: Request,
    clock: ClockDep,
) -> SubscriptionResponse:
    return await get_subscription(session, user.id, request.app.state.settings, clock=clock)


@router.post("/subscription/activate")
async def post_activate_subscription(
    user: CurrentUser,
    session: DatabaseSession,
    request: Request,
    clock: ClockDep,
) -> SubscriptionResponse:
    return await activate_premium(session, user.id, request.app.state.settings, clock=clock)


@router.post(
    "/subscription/cancel",
    responses={409: {"description": "No active Premium subscription to cancel"}},
)
async def post_cancel_subscription(
    user: CurrentUser,
    session: DatabaseSession,
    request: Request,
    clock: ClockDep,
) -> SubscriptionResponse:
    try:
        return await cancel_premium(session, user.id, request.app.state.settings, clock=clock)
    except SubscriptionConflictError as error:
        raise HTTPException(status.HTTP_409_CONFLICT, str(error)) from None


@router.post(
    "/subscription/restore",
    responses={409: {"description": "No active Premium subscription to restore"}},
)
async def post_restore_subscription(
    user: CurrentUser,
    session: DatabaseSession,
    request: Request,
    clock: ClockDep,
) -> SubscriptionResponse:
    try:
        return await restore_premium(session, user.id, request.app.state.settings, clock=clock)
    except SubscriptionConflictError as error:
        raise HTTPException(status.HTTP_409_CONFLICT, str(error)) from None


@router.post(
    "/form-checks/consume",
    responses={402: {"description": "Free AI form check limit reached"}},
)
async def post_consume_form_check(
    payload: FormCheckConsumeRequest,
    user: CurrentUser,
    session: DatabaseSession,
    request: Request,
    clock: ClockDep,
) -> FormCheckConsumeResponse:
    try:
        return await consume_form_check(
            session,
            user.id,
            payload.attempt_id,
            request.app.state.settings,
            clock=clock,
        )
    except FormCheckLimitReachedError:
        raise HTTPException(
            status.HTTP_402_PAYMENT_REQUIRED,
            detail={
                "code": "form_check_limit_reached",
                "message": "Free AI form check limit reached",
            },
        ) from None


@router.put("/tour")
async def put_my_tour_status(
    payload: TourUpdateRequest,
    user: CurrentUser,
    session: DatabaseSession,
    request: Request,
    clock: ClockDep,
) -> SubscriptionResponse:
    return await update_tour_status(
        session,
        user.id,
        payload.status,
        request.app.state.settings,
        clock=clock,
    )
