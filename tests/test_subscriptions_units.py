"""Unit tests for subscription schemas, clock/period reconciliation, and response building."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.features.subscriptions.models import UserSubscription
from app.features.subscriptions.schemas import FormCheckConsumeRequest, TourUpdateRequest
from app.features.subscriptions.service import (
    BILLING_PERIOD_DAYS,
    build_subscription_response,
    reconcile_subscription,
)


def _make_settings(**overrides) -> Settings:
    return Settings(
        _env_file=None,
        database_url="postgresql://user:test@127.0.0.1:5432/test",
        **overrides,
    )


def _make_row(**overrides) -> UserSubscription:
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    defaults = dict(
        user_id=1,
        plan="free",
        premium_started_at=None,
        premium_period_ends_at=None,
        cancel_at_period_end=False,
        free_period_started_at=now,
        free_form_checks_used=0,
        free_agent_answers_used=0,
        tour_status="pending",
        tour_updated_at=None,
        created_at=now,
        updated_at=now,
    )
    defaults.update(overrides)
    return UserSubscription(**defaults)


def test_form_check_consume_request_validation():
    parsed = FormCheckConsumeRequest(attempt_id="  attempt-123  ")
    assert parsed.attempt_id == "attempt-123"

    for invalid in ("", "   ", "x" * 65):
        with pytest.raises(ValidationError):
            FormCheckConsumeRequest(attempt_id=invalid)

    with pytest.raises(ValidationError):
        FormCheckConsumeRequest(attempt_id="ok", extra_field="nope")


def test_tour_update_request_validation():
    assert TourUpdateRequest(status="completed").status == "completed"
    assert TourUpdateRequest(status="dismissed").status == "dismissed"

    for invalid in ("pending", "skipped", ""):
        with pytest.raises(ValidationError):
            TourUpdateRequest(status=invalid)

    with pytest.raises(ValidationError):
        TourUpdateRequest(status="completed", unexpected=True)


def test_reconcile_free_rolling_30_day_cycles():
    t0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    row = _make_row(free_period_started_at=t0, free_form_checks_used=3)

    # Just before 30 days: no reset.
    assert reconcile_subscription(row, t0 + timedelta(days=29, hours=23, minutes=59)) is False
    assert row.free_form_checks_used == 3
    assert row.free_period_started_at == t0

    # Exactly 30 days: advance 1 cycle and reset usage.
    assert reconcile_subscription(row, t0 + timedelta(days=30)) is True
    assert row.free_form_checks_used == 0
    assert row.free_period_started_at == t0 + timedelta(days=30)

    # Multiple cycles elapsed (65 days after the new period start): advance by 2 cycles.
    row.free_form_checks_used = 2
    assert reconcile_subscription(row, t0 + timedelta(days=95)) is True
    assert row.free_form_checks_used == 0
    assert row.free_period_started_at == t0 + timedelta(days=90)


def test_reconcile_premium_simulated_auto_renewal():
    t0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    row = _make_row(
        plan="premium",
        premium_started_at=t0,
        premium_period_ends_at=t0 + timedelta(days=30),
        cancel_at_period_end=False,
    )

    # Before end of period: unchanged.
    assert reconcile_subscription(row, t0 + timedelta(days=29, hours=23)) is False
    assert row.premium_period_ends_at == t0 + timedelta(days=30)

    # At exact renewal boundary: advance 1 period.
    assert reconcile_subscription(row, t0 + timedelta(days=30)) is True
    assert row.plan == "premium"
    assert row.premium_started_at == t0
    assert row.premium_period_ends_at == t0 + timedelta(days=60)

    # Jump ahead across 2.5 periods: advances to strictly after now.
    assert reconcile_subscription(row, t0 + timedelta(days=125)) is True
    assert row.plan == "premium"
    assert row.premium_period_ends_at == t0 + timedelta(days=150)


def test_reconcile_cancelled_premium_expiry_resets_free_allowance_and_clears_window():
    t0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    row = _make_row(
        plan="premium",
        premium_started_at=t0,
        premium_period_ends_at=t0 + timedelta(days=30),
        cancel_at_period_end=True,
        free_period_started_at=t0 - timedelta(days=10),
        free_form_checks_used=3,
    )

    # Before expiry: still Premium.
    assert reconcile_subscription(row, t0 + timedelta(days=29)) is False
    assert row.plan == "premium"

    # At expiry: transitions to Free, clears Premium fields and free window, resets used to 0.
    assert reconcile_subscription(row, t0 + timedelta(days=30)) is True
    assert row.plan == "free"
    assert row.cancel_at_period_end is False
    assert row.premium_started_at is None
    assert row.premium_period_ends_at is None
    assert row.free_form_checks_used == 0
    assert row.free_period_started_at is None


def test_build_subscription_response_free_and_premium_shapes():
    t0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    settings = _make_settings(
        free_form_checks_per_30_days=5,
        free_agent_answers_lifetime=2,
        premium_price_eur=Decimal("7.5"),
    )

    free_row = _make_row(
        free_period_started_at=t0,
        free_form_checks_used=2,
        free_agent_answers_used=1,
    )
    free_resp = build_subscription_response(free_row, settings, t0)
    assert free_resp.plan == "free"
    assert free_resp.is_premium is False
    assert free_resp.premium_price_eur == "7.50"
    assert free_resp.billing_period_days == BILLING_PERIOD_DAYS
    assert free_resp.form_checks.unlimited is False
    assert free_resp.form_checks.limit == 5
    assert free_resp.form_checks.used == 2
    assert free_resp.form_checks.remaining == 3
    assert free_resp.form_checks.period_started_at == t0
    assert free_resp.form_checks.resets_at == t0 + timedelta(days=30)
    assert free_resp.agent_answers.unlimited is False
    assert free_resp.agent_answers.lifetime_limit == 2
    assert free_resp.agent_answers.used == 1
    assert free_resp.agent_answers.remaining == 1
    assert free_resp.tour.status == "pending"
    assert free_resp.tour.updated_at is None
    assert free_resp.server_time == t0

    premium_row = _make_row(
        plan="premium",
        premium_started_at=t0,
        premium_period_ends_at=t0 + timedelta(days=30),
        free_form_checks_used=2,
        free_agent_answers_used=1,
    )
    premium_resp = build_subscription_response(premium_row, settings, t0)
    assert premium_resp.plan == "premium"
    assert premium_resp.is_premium is True
    assert premium_resp.form_checks.unlimited is True
    assert premium_resp.form_checks.limit is None
    assert premium_resp.form_checks.used == 2
    assert premium_resp.form_checks.remaining is None
    assert premium_resp.form_checks.period_started_at is None
    assert premium_resp.form_checks.resets_at is None
    assert premium_resp.agent_answers.unlimited is True
    assert premium_resp.agent_answers.lifetime_limit is None
    assert premium_resp.agent_answers.used == 1
    assert premium_resp.agent_answers.remaining is None
