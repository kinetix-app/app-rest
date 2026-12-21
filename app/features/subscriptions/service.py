from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import cast

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.features.subscriptions.models import FormCheckUsageEvent, UserSubscription
from app.features.subscriptions.schemas import (
    AgentAnswerQuotaResponse,
    FormCheckConsumeResponse,
    FormCheckQuotaResponse,
    PlanName,
    SubscriptionResponse,
    TourStatus,
    TourStatusResponse,
    TourUpdateStatus,
)

BILLING_PERIOD_DAYS = 30
PERIOD_DELTA = timedelta(days=BILLING_PERIOD_DAYS)

Clock = Callable[[], datetime]


class SubscriptionConflictError(Exception):
    """Raised when a subscription state transition is invalid for the current plan."""


class FormCheckLimitReachedError(Exception):
    """Raised when a Free user attempts to consume a form check with zero remaining allowance."""


class AgentAnswerLimitReachedError(Exception):
    """Raised when a Free user attempts an AI trainer analysis with zero remaining allowance."""


def utc_now() -> datetime:
    return datetime.now(UTC)


def _normalize_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def reconcile_subscription(row: UserSubscription, now: datetime) -> bool:
    """Reconcile Premium renewal/expiry and Free 30-day cycle at server UTC time."""
    if row.plan == "premium":
        if row.premium_period_ends_at is not None and now >= row.premium_period_ends_at:
            if row.cancel_at_period_end:
                row.plan = "free"
                row.cancel_at_period_end = False
                row.premium_started_at = None
                row.premium_period_ends_at = None
                row.free_form_checks_used = 0
                row.free_period_started_at = None
                row.updated_at = now
                return True
            elapsed = now - row.premium_period_ends_at
            periods = (elapsed // PERIOD_DELTA) + 1
            row.premium_period_ends_at = row.premium_period_ends_at + periods * PERIOD_DELTA
            row.updated_at = now
            return True
        return False

    if row.free_period_started_at is not None and now >= row.free_period_started_at + PERIOD_DELTA:
        cycles = (now - row.free_period_started_at) // PERIOD_DELTA
        row.free_period_started_at = row.free_period_started_at + cycles * PERIOD_DELTA
        row.free_form_checks_used = 0
        row.updated_at = now
        return True
    return False


def build_subscription_response(
    row: UserSubscription, settings: Settings, now: datetime
) -> SubscriptionResponse:
    is_premium = row.plan == "premium"
    if is_premium:
        form_checks = FormCheckQuotaResponse(
            unlimited=True,
            limit=None,
            used=row.free_form_checks_used,
            remaining=None,
            period_started_at=None,
            resets_at=None,
        )
        agent_answers = AgentAnswerQuotaResponse(
            unlimited=True,
            lifetime_limit=None,
            used=row.free_agent_answers_used,
            remaining=None,
        )
    else:
        form_check_limit = settings.free_form_checks_per_30_days
        form_check_remaining = max(0, form_check_limit - row.free_form_checks_used)
        period_started_at = row.free_period_started_at
        resets_at = period_started_at + PERIOD_DELTA if period_started_at is not None else None
        form_checks = FormCheckQuotaResponse(
            unlimited=False,
            limit=form_check_limit,
            used=row.free_form_checks_used,
            remaining=form_check_remaining,
            period_started_at=period_started_at,
            resets_at=resets_at,
        )
        agent_limit = settings.free_agent_answers_lifetime
        agent_remaining = max(0, agent_limit - row.free_agent_answers_used)
        agent_answers = AgentAnswerQuotaResponse(
            unlimited=False,
            lifetime_limit=agent_limit,
            used=row.free_agent_answers_used,
            remaining=agent_remaining,
        )

    return SubscriptionResponse(
        plan=cast(PlanName, row.plan),
        is_premium=is_premium,
        premium_price_eur=f"{settings.premium_price_eur:.2f}",
        billing_period_days=BILLING_PERIOD_DAYS,
        premium_started_at=row.premium_started_at,
        premium_period_ends_at=row.premium_period_ends_at,
        cancel_at_period_end=row.cancel_at_period_end,
        form_checks=form_checks,
        agent_answers=agent_answers,
        tour=TourStatusResponse(
            status=cast(TourStatus, row.tour_status),
            updated_at=row.tour_updated_at,
        ),
        server_time=now,
    )


async def _get_or_create_for_update(
    session: AsyncSession, user_id: int, now: datetime
) -> UserSubscription:
    stmt = (
        pg_insert(UserSubscription)
        .values(
            user_id=user_id,
            plan="free",
            cancel_at_period_end=False,
            free_period_started_at=now,
            free_form_checks_used=0,
            free_agent_answers_used=0,
            tour_status="pending",
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=[UserSubscription.user_id])
    )
    await session.execute(stmt)
    row = await session.scalar(
        select(UserSubscription).where(UserSubscription.user_id == user_id).with_for_update()
    )
    assert row is not None
    return row


async def get_subscription(
    session: AsyncSession,
    user_id: int,
    settings: Settings,
    clock: Clock = utc_now,
) -> SubscriptionResponse:
    now = _normalize_utc(clock())
    row = await _get_or_create_for_update(session, user_id, now)
    reconcile_subscription(row, now)
    await session.commit()
    return build_subscription_response(row, settings, now)


async def activate_premium(
    session: AsyncSession,
    user_id: int,
    settings: Settings,
    clock: Clock = utc_now,
) -> SubscriptionResponse:
    now = _normalize_utc(clock())
    row = await _get_or_create_for_update(session, user_id, now)
    reconcile_subscription(row, now)
    if row.plan == "free":
        row.plan = "premium"
        row.premium_started_at = now
        row.premium_period_ends_at = now + PERIOD_DELTA
        row.cancel_at_period_end = False
        row.updated_at = now
    elif row.cancel_at_period_end:
        row.cancel_at_period_end = False
        row.updated_at = now
    await session.commit()
    return build_subscription_response(row, settings, now)


async def cancel_premium(
    session: AsyncSession,
    user_id: int,
    settings: Settings,
    clock: Clock = utc_now,
) -> SubscriptionResponse:
    now = _normalize_utc(clock())
    row = await _get_or_create_for_update(session, user_id, now)
    reconcile_subscription(row, now)
    if row.plan != "premium":
        await session.commit()
        raise SubscriptionConflictError("No active Premium subscription to cancel")
    if not row.cancel_at_period_end:
        row.cancel_at_period_end = True
        row.updated_at = now
    await session.commit()
    return build_subscription_response(row, settings, now)


async def restore_premium(
    session: AsyncSession,
    user_id: int,
    settings: Settings,
    clock: Clock = utc_now,
) -> SubscriptionResponse:
    now = _normalize_utc(clock())
    row = await _get_or_create_for_update(session, user_id, now)
    reconcile_subscription(row, now)
    if row.plan != "premium":
        await session.commit()
        raise SubscriptionConflictError("No active Premium subscription to restore")
    if row.cancel_at_period_end:
        row.cancel_at_period_end = False
        row.updated_at = now
    await session.commit()
    return build_subscription_response(row, settings, now)


async def consume_form_check(
    session: AsyncSession,
    user_id: int,
    attempt_id: str,
    settings: Settings,
    clock: Clock = utc_now,
) -> FormCheckConsumeResponse:
    now = _normalize_utc(clock())
    row = await _get_or_create_for_update(session, user_id, now)
    reconcile_subscription(row, now)

    existing = await session.scalar(
        select(FormCheckUsageEvent).where(
            FormCheckUsageEvent.user_id == user_id,
            FormCheckUsageEvent.attempt_id == attempt_id,
        )
    )
    if existing is not None:
        await session.commit()
        return FormCheckConsumeResponse(
            recorded=False,
            counted=existing.counted,
            subscription=build_subscription_response(row, settings, now),
        )

    if row.plan == "premium":
        session.add(
            FormCheckUsageEvent(
                user_id=user_id,
                attempt_id=attempt_id,
                counted=False,
                created_at=now,
            )
        )
        await session.commit()
        return FormCheckConsumeResponse(
            recorded=True,
            counted=False,
            subscription=build_subscription_response(row, settings, now),
        )

    remaining = max(0, settings.free_form_checks_per_30_days - row.free_form_checks_used)
    if remaining <= 0:
        await session.commit()
        raise FormCheckLimitReachedError

    if row.free_period_started_at is None:
        row.free_period_started_at = now
    row.free_form_checks_used += 1
    row.updated_at = now
    session.add(
        FormCheckUsageEvent(
            user_id=user_id,
            attempt_id=attempt_id,
            counted=True,
            created_at=now,
        )
    )
    await session.commit()
    return FormCheckConsumeResponse(
        recorded=True,
        counted=True,
        subscription=build_subscription_response(row, settings, now),
    )


async def ensure_agent_answer_allowed(
    session: AsyncSession,
    user_id: int,
    settings: Settings,
    clock: Clock = utc_now,
) -> None:
    """Verify the user has remaining AI trainer allowance (always allowed on Premium)."""
    now = _normalize_utc(clock())
    row = await _get_or_create_for_update(session, user_id, now)
    reconcile_subscription(row, now)
    if row.plan == "premium":
        await session.commit()
        return
    remaining = max(0, settings.free_agent_answers_lifetime - row.free_agent_answers_used)
    await session.commit()
    if remaining <= 0:
        raise AgentAnswerLimitReachedError


async def record_agent_answer_usage(
    session: AsyncSession,
    user_id: int,
    settings: Settings,
    clock: Clock = utc_now,
) -> bool:
    """Atomically increment Free AI trainer usage inside the caller's open transaction.

    Returns True when a Free-tier answer was counted, False for Premium accounts.
    Does not commit; callers commit alongside persisting the analysis row.
    """
    now = _normalize_utc(clock())
    row = await _get_or_create_for_update(session, user_id, now)
    reconcile_subscription(row, now)
    if row.plan == "premium":
        return False
    remaining = max(0, settings.free_agent_answers_lifetime - row.free_agent_answers_used)
    if remaining <= 0:
        raise AgentAnswerLimitReachedError
    row.free_agent_answers_used += 1
    row.updated_at = now
    return True


async def update_tour_status(
    session: AsyncSession,
    user_id: int,
    status: TourUpdateStatus,
    settings: Settings,
    clock: Clock = utc_now,
) -> SubscriptionResponse:
    now = _normalize_utc(clock())
    row = await _get_or_create_for_update(session, user_id, now)
    reconcile_subscription(row, now)
    row.tour_status = status
    row.tour_updated_at = now
    row.updated_at = now
    await session.commit()
    return build_subscription_response(row, settings, now)
