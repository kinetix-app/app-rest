"""PostgreSQL integration tests for push device registration, sign-out cleanup, and delivery."""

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
from app.features.notifications.models import PushDevice
from app.features.notifications.sender import DeliveryOutcome, PushMessage
from app.main import create_app

pytestmark = [pytest.mark.integration, pytest.mark.anyio]
DEVICES = "/api/v1/me/push-devices"


class FakePushSender:
    def __init__(self, fcm_enabled: bool = True) -> None:
        self.fcm_enabled = fcm_enabled
        self.outcomes: dict[str, DeliveryOutcome] = {}
        self.sent: list[tuple[str, str, PushMessage]] = []

    def supports_provider(self, provider: str) -> bool:
        if provider == "fcm":
            return self.fcm_enabled
        return provider == "expo"

    async def send(self, provider: str, push_token: str, message: PushMessage) -> DeliveryOutcome:
        self.sent.append((provider, push_token, message))
        return self.outcomes.get(push_token, "delivered")

    async def close(self) -> None:
        pass


@pytest.fixture
async def push_api(integration_url):
    schema = "push_" + uuid4().hex
    admin = create_async_engine(integration_url)
    engine = create_async_engine(
        integration_url, connect_args={"options": f"-csearch_path={schema}"}
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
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
        )
        app = create_app(settings)
        async with LifespanManager(app):
            app.state.session_factory = sessions
            sender = FakePushSender(fcm_enabled=True)
            app.state.push_sender = sender
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                alice = httpx.BasicAuth("alice", "password")
                bob = httpx.BasicAuth("bob", "password")
                alice_id = (await client.get("/api/v1/me", auth=alice)).json()["id"]
                bob_id = (await client.get("/api/v1/me", auth=bob)).json()["id"]
                yield SimpleNamespace(
                    client=client,
                    sessions=sessions,
                    sender=sender,
                    alice=alice,
                    bob=bob,
                    alice_id=alice_id,
                    bob_id=bob_id,
                )
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(sa.text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await admin.dispose()


async def test_multi_device_registration_rotation_sign_out_and_account_isolation(push_api):
    api = push_api

    # Register two distinct devices for Alice.
    phone = await api.client.put(
        f"{DEVICES}/inst-phone-001",
        auth=api.alice,
        json={"platform": "android", "provider": "fcm", "push_token": "fcm_token_phone_v1_12345"},
    )
    assert phone.status_code == 200, phone.text
    assert "push_token" not in phone.json()
    assert phone.json()["installation_id"] == "inst-phone-001"

    tablet = await api.client.put(
        f"{DEVICES}/inst-tablet-002",
        auth=api.alice,
        json={"platform": "android", "provider": "fcm", "push_token": "fcm_token_tablet_v1_1234"},
    )
    assert tablet.status_code == 200

    listed = (await api.client.get(DEVICES, auth=api.alice)).json()
    assert [item["installation_id"] for item in listed] == ["inst-phone-001", "inst-tablet-002"]

    # Rotate token on Alice's phone installation in place.
    rotated = await api.client.put(
        f"{DEVICES}/inst-phone-001",
        auth=api.alice,
        json={"platform": "android", "provider": "fcm", "push_token": "fcm_token_phone_v2_99999"},
    )
    assert rotated.status_code == 200
    assert rotated.json()["id"] == phone.json()["id"]

    # Bob cannot delete Alice's registered device.
    bob_delete = await api.client.delete(f"{DEVICES}/inst-tablet-002", auth=api.bob)
    assert bob_delete.status_code == 204
    assert len((await api.client.get(DEVICES, auth=api.alice)).json()) == 2

    # Reassign ownership if Bob signs in on Alice's physical phone and registers the same token.
    reassigned = await api.client.put(
        f"{DEVICES}/inst-phone-001",
        auth=api.bob,
        json={"platform": "android", "provider": "fcm", "push_token": "fcm_token_phone_v2_99999"},
    )
    assert reassigned.status_code == 200
    assert [
        item["installation_id"] for item in (await api.client.get(DEVICES, auth=api.alice)).json()
    ] == ["inst-tablet-002"]
    assert [
        item["installation_id"] for item in (await api.client.get(DEVICES, auth=api.bob)).json()
    ] == ["inst-phone-001"]

    # Signing out unregisters Bob's device so no further notifications arrive on that phone.
    sign_out_del = await api.client.delete(f"{DEVICES}/inst-phone-001", auth=api.bob)
    assert sign_out_del.status_code == 204
    assert (await api.client.get(DEVICES, auth=api.bob)).json() == []
    # Idempotent repeat delete.
    assert (await api.client.delete(f"{DEVICES}/inst-phone-001", auth=api.bob)).status_code == 204


async def test_invalid_tokens_are_pruned_without_blocking_other_devices(push_api):
    api = push_api
    for inst, token in (
        ("inst-good-1", "fcm_valid_device_token_0001"),
        ("inst-dead-2", "fcm_expired_device_token_02"),
        ("inst-flaky-3", "fcm_transient_error_token_3"),
    ):
        resp = await api.client.put(
            f"{DEVICES}/{inst}",
            auth=api.alice,
            json={"platform": "android", "provider": "fcm", "push_token": token},
        )
        assert resp.status_code == 200

    api.sender.outcomes = {
        "fcm_valid_device_token_0001": "delivered",
        "fcm_expired_device_token_02": "invalid_token",
        "fcm_transient_error_token_3": "failed",
    }

    delivery = await api.client.post(
        f"{DEVICES}/test",
        auth=api.alice,
        json={"title": "Test ping", "body": "Checking delivery", "data": {"source": "suite"}},
    )
    assert delivery.status_code == 200, delivery.text
    assert delivery.json() == {
        "attempted": 3,
        "delivered": 1,
        "invalid_removed": 1,
        "failed": 1,
    }

    # Only the permanently invalid token is pruned; healthy and transient-failure devices remain.
    async with api.sessions() as session:
        remaining = (
            await session.scalars(
                sa.select(PushDevice.installation_id)
                .where(PushDevice.user_id == api.alice_id)
                .order_by(PushDevice.id)
            )
        ).all()
    assert remaining == ["inst-good-1", "inst-flaky-3"]

    # If FCM credentials are unconfigured, /test reports 503 clearly.
    api.sender.fcm_enabled = False
    unconfigured = await api.client.post(f"{DEVICES}/test", auth=api.alice)
    assert unconfigured.status_code == 503
