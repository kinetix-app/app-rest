"""Integration tests for friend-only direct league and Jam invitations and inbox records."""

from datetime import UTC, datetime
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
from app.features.notifications.sender import DeliveryOutcome, PushMessage
from app.features.training.models import exercise
from app.main import create_app

pytestmark = [pytest.mark.integration, pytest.mark.anyio]
NAMES = ("alice", "bob", "carol", "dave")


class SpyPushSender:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, PushMessage]] = []

    def supports_provider(self, provider: str) -> bool:
        return provider in ("fcm", "expo")

    async def send(self, provider: str, push_token: str, message: PushMessage) -> DeliveryOutcome:
        self.sent.append((provider, push_token, message))
        return "delivered"

    async def close(self) -> None:
        pass


@pytest.fixture
async def invitations_api(integration_url):
    schema = "direct_inv_" + uuid4().hex
    admin = create_async_engine(integration_url)
    engine = create_async_engine(
        integration_url, connect_args={"options": f"-csearch_path={schema}"}
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    spy_push = SpyPushSender()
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
            basic_auth_users={name: SecretStr("password") for name in NAMES},
            database_url=SecretStr(integration_url.render_as_string(hide_password=False)),
        )
        app = create_app(settings)
        async with LifespanManager(app):
            app.state.session_factory = sessions
            app.state.push_sender = spy_push
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                auth = {name: httpx.BasicAuth(name, "password") for name in NAMES}
                ids = {
                    name: (await client.get("/api/v1/me", auth=value)).json()["id"]
                    for name, value in auth.items()
                }
                for name, value in auth.items():
                    resp = await client.patch(
                        "/api/v1/me/profile", auth=value, json={"display_name": name.title()}
                    )
                    assert resp.status_code == 200, resp.text
                    dev = await client.put(
                        f"/api/v1/me/push-devices/device-{name}-1234",
                        auth=value,
                        json={
                            "platform": "android",
                            "provider": "fcm",
                            "push_token": f"token-{name}-0123456789abcdef",
                        },
                    )
                    assert dev.status_code == 200, dev.text

                # Alice <-> Bob are accepted friends; Alice <-> Carol isAccepted too;
                # Alice -> Dave is only a pending outgoing request (NOT accepted friends).
                for friend in ("bob", "carol"):
                    req = await client.post(
                        "/api/v1/friends/requests",
                        auth=auth["alice"],
                        json={"user_id": ids[friend]},
                    )
                    assert req.status_code == 200
                    acc = await client.post(
                        f"/api/v1/friends/requests/{ids['alice']}/accept",
                        auth=auth[friend],
                    )
                    assert acc.status_code == 200
                pending_req = await client.post(
                    "/api/v1/friends/requests",
                    auth=auth["alice"],
                    json={"user_id": ids["dave"]},
                )
                assert pending_req.status_code == 200
                spy_push.sent.clear()

                async with sessions.begin() as session:
                    exercise_id = await session.scalar(
                        exercise.insert()
                        .values(
                            name="Bench Press",
                            activity_type="gym",
                            source="ascend_edb_v2",
                            external_id="exr_bench",
                            imported_at=datetime.now(UTC),
                        )
                        .returning(exercise.c.id)
                    )
                routine = await client.post(
                    "/api/v1/routines",
                    auth=auth["alice"],
                    json={
                        "name": "Push Day",
                        "exercises": [
                            {
                                "exercise_id": exercise_id,
                                "sets": [{"reps": 8, "weight": {"value": "60", "unit": "kg"}}],
                            }
                        ],
                    },
                )
                assert routine.status_code == 201, routine.text

                yield SimpleNamespace(
                    client=client,
                    auth=auth,
                    ids=ids,
                    spy_push=spy_push,
                    exercise_id=exercise_id,
                    routine_id=routine.json()["id"],
                )
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(sa.text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await admin.dispose()


async def test_league_direct_friend_invitations_and_inbox(invitations_api):
    client = invitations_api.client
    auth = invitations_api.auth
    ids = invitations_api.ids
    spy_push = invitations_api.spy_push

    created = await client.post(
        "/api/v1/leagues",
        auth=auth["alice"],
        json={"name": "Iron League", "timezone": "Europe/Madrid"},
    )
    assert created.status_code == 201, created.text
    league_id = created.json()["id"]

    # Only existing accepted friends (Bob, Carol) appear; pending friend Dave does not.
    invitable = await client.get(
        f"/api/v1/leagues/{league_id}/invitable-friends", auth=auth["alice"]
    )
    assert invitable.status_code == 200
    assert [(item["user"]["id"], item["pending_invitation"]) for item in invitable.json()] == [
        (ids["bob"], False),
        (ids["carol"], False),
    ]

    # Inviting a non-friend (Dave, pending request only) is rejected with 403.
    denied = await client.post(
        f"/api/v1/leagues/{league_id}/direct-invitations",
        auth=auth["alice"],
        json={"user_id": ids["dave"]},
    )
    assert denied.status_code == 403

    # Alice invites Bob; retry is idempotent and does not duplicate notifications or send push.
    first = await client.post(
        f"/api/v1/leagues/{league_id}/direct-invitations",
        auth=auth["alice"],
        json={"user_id": ids["bob"]},
    )
    assert first.status_code == 201, first.text
    invitation_id = first.json()["id"]
    assert first.json()["league_name"] == "Iron League"
    assert first.json()["status"] == "pending"

    retry = await client.post(
        f"/api/v1/leagues/{league_id}/direct-invitations",
        auth=auth["alice"],
        json={"user_id": ids["bob"]},
    )
    assert retry.status_code == 201
    assert retry.json()["id"] == invitation_id
    assert [message.data["kind"] for _, _, message in spy_push.sent] == ["league_invitation"]

    bob_inbox = (await client.get("/api/v1/me/notifications", auth=auth["bob"])).json()
    league_notifs = [n for n in bob_inbox if n["kind"] == "league_invitation"]
    assert len(league_notifs) == 1
    assert league_notifs[0]["target_id"] == invitation_id
    assert league_notifs[0]["actor_id"] == ids["alice"]

    # Carol cannot access Bob's direct invitation.
    outsider = await client.get(
        f"/api/v1/me/league-invitations/{invitation_id}", auth=auth["carol"]
    )
    assert outsider.status_code == 404

    # Bob sees the incoming invitation, declines it, and then Alice can re-invite Bob.
    incoming = await client.get("/api/v1/me/league-invitations", auth=auth["bob"])
    assert [item["id"] for item in incoming.json()] == [invitation_id]

    declined = await client.post(
        f"/api/v1/me/league-invitations/{invitation_id}/decline", auth=auth["bob"]
    )
    assert declined.status_code == 204
    accept_after_decline = await client.post(
        f"/api/v1/me/league-invitations/{invitation_id}/accept", auth=auth["bob"]
    )
    assert accept_after_decline.status_code == 409

    second = await client.post(
        f"/api/v1/leagues/{league_id}/direct-invitations",
        auth=auth["alice"],
        json={"user_id": ids["bob"]},
    )
    assert second.status_code == 201
    second_id = second.json()["id"]
    assert second_id != invitation_id

    accepted = await client.post(
        f"/api/v1/me/league-invitations/{second_id}/accept", auth=auth["bob"]
    )
    assert accepted.status_code == 200, accepted.text
    assert any(m["user_id"] == ids["bob"] for m in accepted.json()["members"])
    assert [(token, message.data["kind"]) for _, token, message in spy_push.sent] == [
        ("token-bob-0123456789abcdef", "league_invitation"),
        ("token-bob-0123456789abcdef", "league_invitation"),
        ("token-alice-0123456789abcdef", "league_accepted"),
    ]

    # Non-admin member Bob cannot list invitable friends or invite people.
    member_denied = await client.get(
        f"/api/v1/leagues/{league_id}/invitable-friends", auth=auth["bob"]
    )
    assert member_denied.status_code == 403

    # Alice receives an in-app league_accepted notification and Bob is no longer invitable.
    alice_inbox = (await client.get("/api/v1/me/notifications", auth=auth["alice"])).json()
    accepted_notifs = [n for n in alice_inbox if n["kind"] == "league_accepted"]
    assert len(accepted_notifs) == 1
    assert accepted_notifs[0]["target_id"] == league_id
    assert accepted_notifs[0]["actor_id"] == ids["bob"]

    already = await client.post(
        f"/api/v1/leagues/{league_id}/direct-invitations",
        auth=auth["alice"],
        json={"user_id": ids["bob"]},
    )
    assert already.status_code == 409

    # Deleting the league removes direct invitations cleanly.
    deleted = await client.delete(f"/api/v1/leagues/{league_id}", auth=auth["alice"])
    assert deleted.status_code == 204


async def test_jam_direct_friend_invitations_and_closure_rules(invitations_api):
    client = invitations_api.client
    auth = invitations_api.auth
    ids = invitations_api.ids
    spy_push = invitations_api.spy_push

    created = await client.post(
        "/api/v1/jams",
        auth=auth["alice"],
        json={"routine_id": invitations_api.routine_id},
    )
    assert created.status_code == 201, created.text
    jam_id = created.json()["jam"]["id"]

    # Only accepted friends Bob and Carol appear; pending request Dave is excluded and rejected.
    invitable = await client.get(f"/api/v1/jams/{jam_id}/invitable-friends", auth=auth["alice"])
    assert invitable.status_code == 200
    assert [(item["user"]["id"], item["pending_invitation"]) for item in invitable.json()] == [
        (ids["bob"], False),
        (ids["carol"], False),
    ]

    denied = await client.post(
        f"/api/v1/jams/{jam_id}/direct-invitations",
        auth=auth["alice"],
        json={"user_id": ids["dave"]},
    )
    assert denied.status_code == 403

    # Invite Bob and Carol; retry Bob is idempotent and sends zero push notifications.
    bob_inv = await client.post(
        f"/api/v1/jams/{jam_id}/direct-invitations",
        auth=auth["alice"],
        json={"user_id": ids["bob"]},
    )
    assert bob_inv.status_code == 201, bob_inv.text
    bob_inv_id = bob_inv.json()["id"]

    retry = await client.post(
        f"/api/v1/jams/{jam_id}/direct-invitations",
        auth=auth["alice"],
        json={"user_id": ids["bob"]},
    )
    assert retry.status_code == 201
    assert retry.json()["id"] == bob_inv_id

    carol_inv = await client.post(
        f"/api/v1/jams/{jam_id}/direct-invitations",
        auth=auth["alice"],
        json={"user_id": ids["carol"]},
    )
    assert carol_inv.status_code == 201
    carol_inv_id = carol_inv.json()["id"]

    # Bob and Carol each get exactly one push naming Alice and the Jam; Bob's retry sent none.
    assert sorted(token for _, token, _ in spy_push.sent) == [
        "token-bob-0123456789abcdef",
        "token-carol-0123456789abcdef",
    ]
    bob_push = next(m for _, t, m in spy_push.sent if t.startswith("token-bob"))
    assert bob_push.body == "Alice invited you to a Jam: Push Day"
    assert bob_push.data == {
        "kind": "jam_invitation",
        "actor_id": str(ids["alice"]),
        "recipient_id": str(ids["bob"]),
        "target_id": str(bob_inv_id),
    }

    bob_inbox = (await client.get("/api/v1/me/notifications", auth=auth["bob"])).json()
    jam_notifs = [n for n in bob_inbox if n["kind"] == "jam_invitation"]
    assert len(jam_notifs) == 1
    assert jam_notifs[0]["target_id"] == bob_inv_id
    assert jam_notifs[0]["actor_id"] == ids["alice"]

    # Bob previews and accepts; Bob is now a participant (cannot invite others as non-creator).
    preview = await client.get(f"/api/v1/me/jam-invitations/{bob_inv_id}", auth=auth["bob"])
    assert preview.status_code == 200
    assert preview.json()["title"] == "Push Day"
    assert preview.json()["is_open"] is True

    joined = await client.post(f"/api/v1/me/jam-invitations/{bob_inv_id}/accept", auth=auth["bob"])
    assert joined.status_code == 200
    assert joined.json()["participant_count"] == 2

    non_creator = await client.get(f"/api/v1/jams/{jam_id}/invitable-friends", auth=auth["bob"])
    assert non_creator.status_code == 403

    already = await client.post(
        f"/api/v1/jams/{jam_id}/direct-invitations",
        auth=auth["alice"],
        json={"user_id": ids["bob"]},
    )
    assert already.status_code == 409

    # Once the Jam ends, Carol's pending invitation shows is_open=False and cannot be joined (410).
    spy_push.sent.clear()
    ended = await client.post(f"/api/v1/jams/{jam_id}/end", auth=auth["alice"])
    assert ended.status_code == 200

    # Only the other active participant (Bob) is notified of the closure, once.
    assert [(t, m.data["kind"]) for _, t, m in spy_push.sent] == [
        ("token-bob-0123456789abcdef", "jam_ended")
    ]
    assert spy_push.sent[0][2].body == "Alice ended the Jam for everyone: Push Day"
    assert spy_push.sent[0][2].data["target_id"] == str(jam_id)
    retry_end = await client.post(f"/api/v1/jams/{jam_id}/end", auth=auth["alice"])
    assert retry_end.status_code == 200
    assert len(spy_push.sent) == 1
    for name, expected in ("bob", 1), ("carol", 0), ("alice", 0):
        inbox = (await client.get("/api/v1/me/notifications", auth=auth[name])).json()
        assert len([n for n in inbox if n["kind"] == "jam_ended"]) == expected
    bob_inbox = (await client.get("/api/v1/me/notifications", auth=auth["bob"])).json()
    closure = next(n for n in bob_inbox if n["kind"] == "jam_ended")
    assert (closure["target_id"], closure["actor_id"]) == (jam_id, ids["alice"])

    carol_preview = await client.get(
        f"/api/v1/me/jam-invitations/{carol_inv_id}", auth=auth["carol"]
    )
    assert carol_preview.status_code == 200
    assert carol_preview.json()["is_open"] is False

    carol_join = await client.post(
        f"/api/v1/me/jam-invitations/{carol_inv_id}/accept", auth=auth["carol"]
    )
    assert carol_join.status_code == 410


async def test_finishing_own_participation_never_sends_a_closure_notification(invitations_api):
    client = invitations_api.client
    auth = invitations_api.auth
    ids = invitations_api.ids
    spy_push = invitations_api.spy_push

    created = await client.post(
        "/api/v1/jams", auth=auth["alice"], json={"routine_id": invitations_api.routine_id}
    )
    jam_id = created.json()["jam"]["id"]
    invitation = await client.post(
        f"/api/v1/jams/{jam_id}/direct-invitations",
        auth=auth["alice"],
        json={"user_id": ids["bob"]},
    )
    joined = await client.post(
        f"/api/v1/me/jam-invitations/{invitation.json()['id']}/accept", auth=auth["bob"]
    )
    assert joined.status_code == 200
    spy_push.sent.clear()

    for name in ("bob", "alice"):
        path = f"/api/v1/session-drafts/{uuid4()}"
        body = {
            "name": "Push Day",
            "routine_id": None,
            "jam_id": jam_id,
            "started_at": "2026-12-03T10:00:00Z",
            "exercises": [
                {
                    "client_id": str(uuid4()),
                    "exercise_id": invitations_api.exercise_id,
                    "sets": [
                        {
                            "client_id": str(uuid4()),
                            "reps": 8,
                            "weight": {"value": "60", "unit": "kg"},
                            "completed": True,
                        }
                    ],
                }
            ],
        }
        assert (await client.put(path, auth=auth[name], json=body)).status_code == 200
        finished = await client.post(
            path + "/finish", auth=auth[name], json={"ended_at": "2026-12-03T10:30:00Z"}
        )
        assert finished.status_code in (200, 201), finished.text

    # Neither finishing one's own workout nor the automatic close notifies anybody.
    assert spy_push.sent == []
    for name in ("alice", "bob"):
        inbox = (await client.get("/api/v1/me/notifications", auth=auth[name])).json()
        assert [n for n in inbox if n["kind"] == "jam_ended"] == []
