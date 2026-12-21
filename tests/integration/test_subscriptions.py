"""PostgreSQL integration tests for subscriptions, free quota metering, and onboarding tour."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from asgi_lifespan import LifespanManager
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.features.subscriptions.models import FormCheckUsageEvent, UserSubscription
from app.main import create_app

pytestmark = [pytest.mark.integration, pytest.mark.anyio]

SUBSCRIPTION_URL = "/api/v1/me/subscription"
ACTIVATE_URL = "/api/v1/me/subscription/activate"
CANCEL_URL = "/api/v1/me/subscription/cancel"
RESTORE_URL = "/api/v1/me/subscription/restore"
CONSUME_URL = "/api/v1/me/form-checks/consume"
TOUR_URL = "/api/v1/me/tour"


class FakeClock:
    def __init__(self, initial: datetime) -> None:
        self.current = initial

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **kwargs) -> datetime:
        self.current = self.current + timedelta(**kwargs)
        return self.current


async def _make_subscription_api(integration_url, **settings_overrides):
    schema = "sub_" + uuid4().hex
    admin = create_async_engine(integration_url)
    engine = create_async_engine(
        integration_url, connect_args={"options": f"-csearch_path={schema}"}
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async with admin.begin() as connection:
        await connection.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
        await connection.execute(sa.text(f'SET LOCAL search_path TO "{schema}"'))

        def migrate(conn):
            config = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
            config.attributes["connection"] = conn
            command.upgrade(config, "head")

        await connection.run_sync(migrate)

    settings = Settings(
        _env_file=None,
        app_env="test",
        auth_mode="basic",
        basic_auth_users={name: SecretStr("password") for name in ("alice", "bob")},
        database_url=SecretStr(integration_url.render_as_string(hide_password=False)),
        **settings_overrides,
    )
    app = create_app(settings)
    clock = FakeClock(datetime(2026, 12, 1, 12, 0, tzinfo=UTC))

    return SimpleNamespace(
        schema=schema,
        admin=admin,
        engine=engine,
        sessions=sessions,
        app=app,
        clock=clock,
    )


async def _cleanup_subscription_api(ctx):
    await ctx.engine.dispose()
    async with ctx.admin.begin() as connection:
        await connection.execute(sa.text(f'DROP SCHEMA IF EXISTS "{ctx.schema}" CASCADE'))
    await ctx.admin.dispose()


@pytest.fixture
async def sub_api(integration_url):
    ctx = await _make_subscription_api(integration_url)
    try:
        async with LifespanManager(ctx.app):
            ctx.app.state.session_factory = ctx.sessions
            ctx.app.state.clock = ctx.clock
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=ctx.app), base_url="http://test"
            ) as client:
                alice = httpx.BasicAuth("alice", "password")
                bob = httpx.BasicAuth("bob", "password")
                alice_id = (await client.get("/api/v1/me", auth=alice)).json()["id"]
                bob_id = (await client.get("/api/v1/me", auth=bob)).json()["id"]
                yield SimpleNamespace(
                    client=client,
                    sessions=ctx.sessions,
                    clock=ctx.clock,
                    alice=alice,
                    bob=bob,
                    alice_id=alice_id,
                    bob_id=bob_id,
                )
    finally:
        await _cleanup_subscription_api(ctx)


async def test_bootstrap_tour_persistence_and_two_account_isolation(sub_api):
    api = sub_api

    # First access initializes Free plan, 30-day window at now, and pending tour.
    alice_sub = await api.client.get(SUBSCRIPTION_URL, auth=api.alice)
    assert alice_sub.status_code == 200, alice_sub.text
    body = alice_sub.json()
    assert body["plan"] == "free"
    assert body["is_premium"] is False
    assert body["premium_price_eur"] == "4.99"
    assert body["billing_period_days"] == 30
    assert body["form_checks"] == {
        "unlimited": False,
        "limit": 3,
        "used": 0,
        "remaining": 3,
        "period_started_at": "2026-12-01T12:00:00Z",
        "resets_at": "2026-12-31T12:00:00Z",
    }
    assert body["agent_answers"] == {
        "unlimited": False,
        "lifetime_limit": 1,
        "used": 0,
        "remaining": 1,
    }
    assert body["tour"] == {"status": "pending", "updated_at": None}
    assert body["server_time"] == "2026-12-01T12:00:00Z"

    # Alice completes the tour; Bob dismisses it; state persists and stays isolated.
    api.clock.advance(minutes=5)
    alice_tour = await api.client.put(TOUR_URL, auth=api.alice, json={"status": "completed"})
    assert alice_tour.status_code == 200
    assert alice_tour.json()["tour"] == {
        "status": "completed",
        "updated_at": "2026-12-01T12:05:00Z",
    }

    bob_initial = await api.client.get(SUBSCRIPTION_URL, auth=api.bob)
    assert bob_initial.json()["tour"] == {"status": "pending", "updated_at": None}

    api.clock.advance(minutes=1)
    bob_tour = await api.client.put(TOUR_URL, auth=api.bob, json={"status": "dismissed"})
    assert bob_tour.status_code == 200
    assert bob_tour.json()["tour"] == {
        "status": "dismissed",
        "updated_at": "2026-12-01T12:06:00Z",
    }

    # Repeat login / fetch reflects persisted tour statuses independently.
    assert (await api.client.get(SUBSCRIPTION_URL, auth=api.alice)).json()["tour"][
        "status"
    ] == "completed"
    assert (await api.client.get(SUBSCRIPTION_URL, auth=api.bob)).json()["tour"][
        "status"
    ] == "dismissed"

    # Alice upgrades to Premium; Bob remains Free.
    assert (await api.client.post(ACTIVATE_URL, auth=api.alice)).json()["is_premium"] is True
    assert (await api.client.get(SUBSCRIPTION_URL, auth=api.bob)).json()["is_premium"] is False


async def test_free_consume_idempotency_402_and_rolling_30_day_reset(sub_api):
    api = sub_api

    # Consume 1st check.
    r1 = await api.client.post(CONSUME_URL, auth=api.alice, json={"attempt_id": "att-1"})
    assert r1.status_code == 200, r1.text
    assert r1.json()["recorded"] is True
    assert r1.json()["counted"] is True
    assert r1.json()["subscription"]["form_checks"]["used"] == 1
    assert r1.json()["subscription"]["form_checks"]["remaining"] == 2

    # Duplicate attempt_id is idempotent and does not double-charge.
    r1_dup = await api.client.post(CONSUME_URL, auth=api.alice, json={"attempt_id": "  att-1  "})
    assert r1_dup.status_code == 200
    assert r1_dup.json()["recorded"] is False
    assert r1_dup.json()["counted"] is True
    assert r1_dup.json()["subscription"]["form_checks"]["used"] == 1
    assert r1_dup.json()["subscription"]["form_checks"]["remaining"] == 2

    # Consume 2nd and 3rd checks.
    assert (
        await api.client.post(CONSUME_URL, auth=api.alice, json={"attempt_id": "att-2"})
    ).status_code == 200
    r3 = await api.client.post(CONSUME_URL, auth=api.alice, json={"attempt_id": "att-3"})
    assert r3.status_code == 200
    assert r3.json()["subscription"]["form_checks"]["remaining"] == 0

    # 4th distinct check returns 402 Payment Required with structured detail.
    r4 = await api.client.post(CONSUME_URL, auth=api.alice, json={"attempt_id": "att-4"})
    assert r4.status_code == 402
    assert r4.json()["detail"] == {
        "code": "form_check_limit_reached",
        "message": "Free AI form check limit reached",
    }

    # Replaying an already-recorded attempt_id still returns 200 idempotently even at 0 remaining.
    r3_dup = await api.client.post(CONSUME_URL, auth=api.alice, json={"attempt_id": "att-3"})
    assert r3_dup.status_code == 200
    assert r3_dup.json()["recorded"] is False
    assert r3_dup.json()["counted"] is True

    # Advance 29 days: still exhausted.
    api.clock.advance(days=29, hours=23)
    assert (
        await api.client.post(CONSUME_URL, auth=api.alice, json={"attempt_id": "att-5"})
    ).status_code == 402

    # Advance past 30 days: rolling cycle resets allowance to 3 and advances period start.
    api.clock.advance(hours=1)
    reset_sub = (await api.client.get(SUBSCRIPTION_URL, auth=api.alice)).json()
    assert reset_sub["form_checks"]["used"] == 0
    assert reset_sub["form_checks"]["remaining"] == 3
    assert reset_sub["form_checks"]["period_started_at"] == "2026-12-31T12:00:00Z"
    assert reset_sub["form_checks"]["resets_at"] == "2027-01-30T12:00:00Z"

    # Can now consume again.
    r_after_reset = await api.client.post(CONSUME_URL, auth=api.alice, json={"attempt_id": "att-5"})
    assert r_after_reset.status_code == 200
    assert r_after_reset.json()["subscription"]["form_checks"]["used"] == 1


async def test_concurrent_last_credit_attempts_allow_only_one(sub_api):
    api = sub_api

    # Use 2 of 3 credits so only 1 credit remains.
    assert (
        await api.client.post(CONSUME_URL, auth=api.alice, json={"attempt_id": "pre-1"})
    ).status_code == 200
    assert (
        await api.client.post(CONSUME_URL, auth=api.alice, json={"attempt_id": "pre-2"})
    ).status_code == 200

    # Race two distinct attempts concurrently across two real DB sessions.
    res_a, res_b = await asyncio.gather(
        api.client.post(CONSUME_URL, auth=api.alice, json={"attempt_id": "race-a"}),
        api.client.post(CONSUME_URL, auth=api.alice, json={"attempt_id": "race-b"}),
    )
    statuses = sorted([res_a.status_code, res_b.status_code])
    assert statuses == [200, 402]

    # Verify DB state: exactly 3 counted usage events and free_form_checks_used == 3.
    async with api.sessions() as session:
        row = await session.get(UserSubscription, api.alice_id)
        assert row is not None
        assert row.free_form_checks_used == 3
        events = (
            await session.scalars(
                sa.select(FormCheckUsageEvent).where(FormCheckUsageEvent.user_id == api.alice_id)
            )
        ).all()
        assert len(events) == 3


async def test_premium_lifecycle_auto_renewal_cancel_restore_and_expiry_fresh_free(sub_api):
    api = sub_api

    # Cancel and restore return 409 when Free.
    assert (await api.client.post(CANCEL_URL, auth=api.alice)).status_code == 409
    assert (await api.client.post(RESTORE_URL, auth=api.alice)).status_code == 409

    # Exhaust Free credits before upgrading.
    for idx in range(3):
        assert (
            await api.client.post(CONSUME_URL, auth=api.alice, json={"attempt_id": f"free-{idx}"})
        ).status_code == 200

    # One-tap mock Premium activation.
    act = await api.client.post(ACTIVATE_URL, auth=api.alice)
    assert act.status_code == 200
    act_body = act.json()
    assert act_body["plan"] == "premium"
    assert act_body["is_premium"] is True
    assert act_body["premium_started_at"] == "2026-12-01T12:00:00Z"
    assert act_body["premium_period_ends_at"] == "2026-12-31T12:00:00Z"
    assert act_body["cancel_at_period_end"] is False
    assert act_body["form_checks"]["unlimited"] is True
    assert act_body["form_checks"]["limit"] is None
    assert act_body["form_checks"]["remaining"] is None
    assert act_body["form_checks"]["period_started_at"] is None
    assert act_body["form_checks"]["resets_at"] is None
    assert act_body["agent_answers"]["unlimited"] is True
    assert act_body["agent_answers"]["lifetime_limit"] is None
    assert act_body["agent_answers"]["remaining"] is None

    # Premium consume records event with counted=False and succeeds unlimitedly.
    prem_consume = await api.client.post(CONSUME_URL, auth=api.alice, json={"attempt_id": "prem-1"})
    assert prem_consume.status_code == 200
    assert prem_consume.json()["recorded"] is True
    assert prem_consume.json()["counted"] is False

    # Simulated 30-day auto-renewal when not cancelled.
    api.clock.advance(days=30)
    renewed = (await api.client.get(SUBSCRIPTION_URL, auth=api.alice)).json()
    assert renewed["plan"] == "premium"
    assert renewed["premium_started_at"] == "2026-12-01T12:00:00Z"
    assert renewed["premium_period_ends_at"] == "2027-01-30T12:00:00Z"

    # Cancel schedules end-of-period cancellation while keeping Premium active.
    cancelled = await api.client.post(CANCEL_URL, auth=api.alice)
    assert cancelled.status_code == 200
    assert cancelled.json()["is_premium"] is True
    assert cancelled.json()["cancel_at_period_end"] is True

    # Restore clears cancel_at_period_end before expiry.
    restored = await api.client.post(RESTORE_URL, auth=api.alice)
    assert restored.status_code == 200
    assert restored.json()["is_premium"] is True
    assert restored.json()["cancel_at_period_end"] is False

    # Cancel again, then activate idempotently also clears cancel_at_period_end.
    assert (await api.client.post(CANCEL_URL, auth=api.alice)).json()[
        "cancel_at_period_end"
    ] is True
    re_activated = await api.client.post(ACTIVATE_URL, auth=api.alice)
    assert re_activated.status_code == 200
    assert re_activated.json()["cancel_at_period_end"] is False
    assert re_activated.json()["premium_period_ends_at"] == "2027-01-30T12:00:00Z"

    # Cancel and let period expire -> fresh Free allowance, window starts on next counted result.
    assert (await api.client.post(CANCEL_URL, auth=api.alice)).status_code == 200
    api.clock.advance(days=30)

    expired = (await api.client.get(SUBSCRIPTION_URL, auth=api.alice)).json()
    assert expired["plan"] == "free"
    assert expired["is_premium"] is False
    assert expired["cancel_at_period_end"] is False
    assert expired["premium_started_at"] is None
    assert expired["premium_period_ends_at"] is None
    assert expired["form_checks"]["used"] == 0
    assert expired["form_checks"]["remaining"] == 3
    assert expired["form_checks"]["period_started_at"] is None
    assert expired["form_checks"]["resets_at"] is None

    # Cancel/restore now return 409 because Premium expired.
    assert (await api.client.post(CANCEL_URL, auth=api.alice)).status_code == 409
    assert (await api.client.post(RESTORE_URL, auth=api.alice)).status_code == 409

    # Next successful form-check result starts the new 30-day Free window at that timestamp.
    api.clock.advance(days=4)
    post_expiry = await api.client.post(
        CONSUME_URL, auth=api.alice, json={"attempt_id": "post-exp-1"}
    )
    assert post_expiry.status_code == 200
    assert post_expiry.json()["counted"] is True
    fc = post_expiry.json()["subscription"]["form_checks"]
    assert fc["used"] == 1
    assert fc["remaining"] == 2
    assert fc["period_started_at"] == "2027-02-03T12:00:00Z"
    assert fc["resets_at"] == "2027-03-05T12:00:00Z"


async def test_configurable_limits_and_zero_free_allowance(integration_url):
    ctx = await _make_subscription_api(
        integration_url,
        free_form_checks_per_30_days=0,
        free_agent_answers_lifetime=5,
        premium_price_eur=Decimal("9.90"),
    )
    try:
        async with LifespanManager(ctx.app):
            ctx.app.state.session_factory = ctx.sessions
            ctx.app.state.clock = ctx.clock
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=ctx.app), base_url="http://test"
            ) as client:
                alice = httpx.BasicAuth("alice", "password")
                sub = (await client.get(SUBSCRIPTION_URL, auth=alice)).json()
                assert sub["premium_price_eur"] == "9.90"
                assert sub["form_checks"]["limit"] == 0
                assert sub["form_checks"]["remaining"] == 0
                assert sub["agent_answers"]["lifetime_limit"] == 5
                assert sub["agent_answers"]["remaining"] == 5

                # Immediately returns 402 with 0 allowance.
                denied = await client.post(CONSUME_URL, auth=alice, json={"attempt_id": "zero-1"})
                assert denied.status_code == 402
                assert denied.json()["detail"]["code"] == "form_check_limit_reached"
    finally:
        await _cleanup_subscription_api(ctx)
