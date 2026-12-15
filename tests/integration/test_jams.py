import asyncio
import json
from base64 import b64encode
from datetime import UTC, datetime, timedelta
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
from app.features.jams.models import jam, jam_link
from app.features.posts.models import post
from app.features.training.models import exercise
from app.main import create_app

pytestmark = [pytest.mark.integration, pytest.mark.anyio]
JAMS = "/api/v1/jams"
INVITATIONS = "/api/v1/jam-invitations"
NAMES = ("alice", "bob", "carol")


@pytest.fixture
async def jams_api(integration_url):
    schema = "jams_" + uuid4().hex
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
            basic_auth_users={name: SecretStr("password") for name in NAMES},
            database_url=SecretStr(integration_url.render_as_string(hide_password=False)),
        )
        app = create_app(settings)
        async with LifespanManager(app):
            app.state.session_factory = sessions
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                auth = {name: httpx.BasicAuth(name, "password") for name in NAMES}
                ids = {
                    name: (await client.get("/api/v1/me", auth=value)).json()["id"]
                    for name, value in auth.items()
                }
                for name, value in auth.items():
                    profile = await client.patch(
                        "/api/v1/me/profile", auth=value, json={"display_name": name.title()}
                    )
                    assert profile.status_code == 200, profile.text
                async with sessions.begin() as session:
                    catalogue = [
                        await session.scalar(
                            exercise.insert()
                            .values(
                                name=f"Catalogue {i}",
                                activity_type="gym",
                                source="ascend_edb_v2",
                                external_id=f"exr_{i}",
                                imported_at=datetime.now(UTC),
                            )
                            .returning(exercise.c.id)
                        )
                        for i in range(2)
                    ]
                    # A private exercise of Alice's: her friends cannot perform it.
                    private = await session.scalar(
                        exercise.insert()
                        .values(name="Alice's move", activity_type="gym", user_id=ids["alice"])
                        .returning(exercise.c.id)
                    )
                yield SimpleNamespace(
                    app=app,
                    client=client,
                    sessions=sessions,
                    catalogue=catalogue,
                    private=private,
                    **auth,
                    **{f"{name}_id": value for name, value in ids.items()},
                )
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(sa.text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await admin.dispose()


async def befriend(api, requester, requester_id, accepter, accepter_id):
    response = await api.client.post(
        "/api/v1/friends/requests", auth=requester, json={"user_id": accepter_id}
    )
    assert response.status_code in (200, 201), response.text
    response = await api.client.post(
        f"/api/v1/friends/requests/{requester_id}/accept", auth=accepter
    )
    assert response.status_code == 200, response.text


async def routine(api, auth, exercises):
    response = await api.client.post(
        "/api/v1/routines",
        auth=auth,
        json={
            "name": "Leg day",
            "exercises": [
                {
                    "exercise_id": value,
                    "sets": [{"reps": 8, "weight": {"value": "60", "unit": "kg"}}],
                }
                for value in exercises
            ],
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def created_jam(api, exercises=None):
    routine_id = await routine(api, api.alice, exercises or api.catalogue)
    response = await api.client.post(JAMS, auth=api.alice, json={"routine_id": routine_id})
    assert response.status_code == 201, response.text
    return routine_id, response.json()


async def count(api, table):
    async with api.sessions() as session:
        return await session.scalar(sa.select(sa.func.count()).select_from(table))


def draft(api, jam_id):
    return {
        "name": "Leg day",
        "routine_id": None,
        "jam_id": jam_id,
        "started_at": "2026-12-03T10:00:00Z",
        "exercises": [
            {
                "client_id": str(uuid4()),
                "exercise_id": api.catalogue[0],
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


async def test_friend_joins_a_created_jam_through_its_link(jams_api):
    api = jams_api
    await befriend(api, api.alice, api.alice_id, api.bob, api.bob_id)
    _, created = await created_jam(api)
    detail, link = created["jam"], created["link"]
    # AC01: the created Jam provides a link that refers to it.
    assert (detail["title"], detail["is_open"], detail["is_creator"]) == ("Leg day", True, True)
    assert [item["person"]["id"] for item in detail["participants"]] == [api.alice_id]
    assert link["token"] and link["expires_at"] == detail["expires_at"]
    created_at = datetime.fromisoformat(detail["created_at"])
    assert datetime.fromisoformat(detail["expires_at"]) - created_at == timedelta(hours=24)
    async with api.sessions() as session:
        stored = await session.scalar(sa.select(jam_link.c.token_hash))
    assert stored != link["token"] and len(stored) == 64

    preview = await api.client.get(f"{INVITATIONS}/{link['token']}", auth=api.bob)
    assert preview.status_code == 200, preview.text
    assert preview.json()["jam_id"] == detail["id"]
    assert (preview.json()["participant_count"], preview.json()["already_joined"]) == (1, False)
    assert preview.json()["creator"]["id"] == api.alice_id

    # AC02/AC03: a second account joins that Jam, not an unrelated individual workout.
    joined = await api.client.post(f"{INVITATIONS}/{link['token']}/join", auth=api.bob)
    assert joined.status_code == 200, joined.text
    body = joined.json()
    assert body["id"] == detail["id"] and body["is_creator"] is False
    assert [item["person"]["id"] for item in body["participants"]] == [api.alice_id, api.bob_id]
    assert (await api.client.get("/api/v1/session-drafts", auth=api.bob)).json() is None
    assert (await api.client.get("/api/v1/sessions", auth=api.bob)).json()["items"] == []
    # AC04: creating, sharing and joining never publish a post.
    assert await count(api, post) == 0

    again = await api.client.post(f"{INVITATIONS}/{link['token']}/join", auth=api.bob)
    assert again.json()["participant_count"] == 2
    preview = await api.client.get(f"{INVITATIONS}/{link['token']}", auth=api.bob)
    assert preview.json()["already_joined"] is True
    listed = (await api.client.get(JAMS, auth=api.bob)).json()["items"]
    assert [(item["id"], item["participant_count"]) for item in listed] == [(detail["id"], 2)]
    seen = await api.client.get(f"{JAMS}/{detail['id']}", auth=api.alice)
    assert seen.json()["participant_count"] == 2


async def test_only_the_creators_friends_join_while_the_jam_is_open(jams_api):
    api = jams_api
    await befriend(api, api.alice, api.alice_id, api.bob, api.bob_id)
    _, created = await created_jam(api)
    jam_id, token = created["jam"]["id"], created["link"]["token"]
    path = f"{INVITATIONS}/{token}"

    assert (await api.client.get(f"{INVITATIONS}/unknown", auth=api.bob)).status_code == 404
    assert (await api.client.post(f"{INVITATIONS}/unknown/join", auth=api.bob)).status_code == 404
    # Carol is not Alice's friend: the link does not let her in or reveal the Jam.
    assert (await api.client.get(path, auth=api.carol)).status_code == 403
    assert (await api.client.post(path + "/join", auth=api.carol)).status_code == 403
    assert (await api.client.get(f"{JAMS}/{jam_id}", auth=api.carol)).status_code == 404
    assert (await api.client.get(f"{JAMS}/{jam_id}/workout", auth=api.carol)).status_code == 404

    await api.client.post(path + "/join", auth=api.bob)
    # Only the creator shares more links; ending is open to every participant (Kinetix-043).
    assert (await api.client.post(f"{JAMS}/{jam_id}/links", auth=api.bob)).status_code == 403
    second = await api.client.post(f"{JAMS}/{jam_id}/links", auth=api.alice)
    assert second.status_code == 201 and second.json()["token"] != token

    ended = await api.client.post(f"{JAMS}/{jam_id}/end", auth=api.alice)
    assert ended.status_code == 200
    assert (ended.json()["is_open"], ended.json()["ended_at"] is not None) == (False, True)
    first_end = ended.json()["ended_at"]
    assert (await api.client.post(f"{JAMS}/{jam_id}/end", auth=api.alice)).json()[
        "ended_at"
    ] == first_end
    # Once ended, no link works, even for a new friend.
    await befriend(api, api.carol, api.carol_id, api.alice, api.alice_id)
    for value in (token, second.json()["token"]):
        response = await api.client.post(f"{INVITATIONS}/{value}/join", auth=api.carol)
        assert response.status_code == 410
    assert (await api.client.post(f"{JAMS}/{jam_id}/links", auth=api.alice)).status_code == 410
    assert (await api.client.get(f"{JAMS}/{jam_id}/workout", auth=api.bob)).status_code == 410

    # A Jam closes by itself 24 hours after it was created.
    _, other = await created_jam(api)
    async with api.sessions.begin() as session:
        await session.execute(
            sa.update(jam)
            .where(jam.c.id == other["jam"]["id"])
            .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
    expired = f"{INVITATIONS}/{other['link']['token']}"
    assert (await api.client.get(expired, auth=api.carol)).status_code == 410
    assert (await api.client.post(expired + "/join", auth=api.carol)).status_code == 410
    detail = await api.client.get(f"{JAMS}/{other['jam']['id']}", auth=api.alice)
    assert detail.json()["is_open"] is False


async def test_jams_are_created_only_on_your_own_routines(jams_api):
    api = jams_api
    bobs = await routine(api, api.bob, api.catalogue[:1])
    for body in ({"routine_id": bobs}, {"routine_id": 2**62}, {"routine_id": "1"}, {}):
        response = await api.client.post(JAMS, auth=api.alice, json=body)
        assert response.status_code == 422, body
    assert await count(api, jam) == 0
    assert (await api.client.get(f"{JAMS}/{2**62}", auth=api.alice)).status_code == 404


async def test_participants_start_the_jam_workout_and_finishing_links_it(jams_api):
    api = jams_api
    await befriend(api, api.alice, api.alice_id, api.bob, api.bob_id)
    routine_id, created = await created_jam(api, [api.catalogue[0], api.private])
    jam_id, token = created["jam"]["id"], created["link"]["token"]
    await api.client.post(f"{INVITATIONS}/{token}/join", auth=api.bob)

    workout = await api.client.get(f"{JAMS}/{jam_id}/workout", auth=api.bob)
    assert workout.status_code == 200, workout.text
    body = workout.json()
    assert body["title"] == "Leg day"
    assert [item["exercise"]["id"] for item in body["exercises"]] == [api.catalogue[0]]
    assert body["exercises"][0]["sets"][0]["reps"] == 8
    assert body["exercises"][0]["sets"][0]["weight_kg"] == "60.00"
    assert body["skipped_exercises"] == ["Alice's move"]
    own = (await api.client.get(f"{JAMS}/{jam_id}/workout", auth=api.alice)).json()
    assert [item["exercise"]["id"] for item in own["exercises"]] == [
        api.catalogue[0],
        api.private,
    ]

    # Someone outside the Jam cannot attach a workout to it.
    outsider = await api.client.put(
        f"/api/v1/session-drafts/{uuid4()}", auth=api.carol, json=draft(api, jam_id)
    )
    assert outsider.status_code == 422

    key = uuid4()
    path = f"/api/v1/session-drafts/{key}"
    saved = await api.client.put(path, auth=api.bob, json=draft(api, jam_id))
    assert saved.status_code == 200, saved.text
    assert saved.json()["jam_id"] == jam_id
    assert (await api.client.get("/api/v1/session-drafts", auth=api.bob)).json()["jam_id"] == jam_id
    moved = await api.client.put(path, auth=api.bob, json=draft(api, None))
    assert moved.status_code == 409
    finished = await api.client.post(
        path + "/finish", auth=api.bob, json={"ended_at": "2026-12-03T10:30:00Z"}
    )
    assert finished.status_code == 200, finished.text
    detail = (await api.client.get(f"{JAMS}/{jam_id}", auth=api.bob)).json()
    assert detail["my_session_id"] == finished.json()["id"]
    assert {item["person"]["id"]: item["finished"] for item in detail["participants"]} == {
        api.alice_id: False,
        api.bob_id: True,
    }
    assert (await api.client.get(f"{JAMS}/{jam_id}", auth=api.alice)).json()[
        "my_session_id"
    ] is None
    assert await count(api, post) == 0

    # Solo drafts keep working without a Jam.
    solo = draft(api, None)
    del solo["jam_id"]
    response = await api.client.put(f"/api/v1/session-drafts/{uuid4()}", auth=api.alice, json=solo)
    assert response.status_code == 200, response.text
    assert response.json()["jam_id"] is None
    await api.client.delete(
        f"/api/v1/session-drafts/{response.json()['client_session_id']}", auth=api.alice
    )

    deleted = await api.client.delete(f"/api/v1/routines/{routine_id}", auth=api.alice)
    assert deleted.status_code == 204, deleted.text
    gone = await api.client.get(f"{JAMS}/{jam_id}/workout", auth=api.bob)
    assert gone.status_code == 404


async def test_participants_follow_each_others_sets_live_and_after_finishing(jams_api):
    api = jams_api
    await befriend(api, api.alice, api.alice_id, api.bob, api.bob_id)
    _, created = await created_jam(api)
    jam_id, token = created["jam"]["id"], created["link"]["token"]
    await api.client.post(f"{INVITATIONS}/{token}/join", auth=api.bob)
    progress = f"{JAMS}/{jam_id}/progress"
    assert (await api.client.get(progress, auth=api.carol)).status_code == 404
    body = (await api.client.get(progress, auth=api.alice)).json()
    assert [(item["person"]["id"], item["status"]) for item in body["participants"]] == [
        (api.alice_id, "joined"),
        (api.bob_id, "joined"),
    ]

    # Bob trains: only his confirmed sets are visible, converted to kg.
    data = draft(api, jam_id)
    data["exercises"][0]["sets"].append(
        {"client_id": str(uuid4()), "reps": None, "weight": None, "completed": False}
    )
    data["exercises"][0]["sets"][0]["weight"] = {"value": "100", "unit": "lb"}
    path = f"/api/v1/session-drafts/{uuid4()}"
    assert (await api.client.put(path, auth=api.bob, json=data)).status_code == 200
    # A solo workout of Alice's is not part of the Jam.
    solo = draft(api, None)
    await api.client.put(f"/api/v1/session-drafts/{uuid4()}", auth=api.alice, json=solo)
    body = (await api.client.get(progress, auth=api.alice)).json()
    alice, bob = body["participants"]
    assert (alice["status"], alice["exercises"]) == ("joined", [])
    assert bob["status"] == "training"
    assert bob["exercises"] == [
        {
            "exercise_id": api.catalogue[0],
            "name": "Catalogue 0",
            "image_url": None,
            "sets": [
                {
                    "set_number": 1,
                    "reps": 8,
                    "weight_kg": "45.36",
                    "duration_seconds": None,
                    "distance_km": None,
                }
            ],
        }
    ]

    await api.client.post(path + "/finish", auth=api.bob, json={"ended_at": "2026-12-03T10:30:00Z"})
    bob = (await api.client.get(progress, auth=api.alice)).json()["participants"][1]
    assert bob["status"] == "finished"
    assert [len(item["sets"]) for item in bob["exercises"]] == [1]
    assert bob["exercises"][0]["sets"][0]["reps"] == 8


async def test_a_jam_workout_can_be_shared_as_done_together(jams_api):
    api = jams_api
    await befriend(api, api.alice, api.alice_id, api.bob, api.bob_id)
    _, created = await created_jam(api)
    jam_id, token = created["jam"]["id"], created["link"]["token"]
    await api.client.post(f"{INVITATIONS}/{token}/join", auth=api.bob)
    path = f"/api/v1/session-drafts/{uuid4()}"
    await api.client.put(path, auth=api.bob, json=draft(api, jam_id))
    finished = await api.client.post(
        path + "/finish", auth=api.bob, json={"ended_at": "2026-12-03T10:30:00Z"}
    )
    session_id = finished.json()["id"]

    options = (await api.client.get("/api/v1/posts/workout-options", auth=api.bob)).json()
    assert options["items"][0]["jam"] == {
        "id": jam_id,
        "title": "Leg day",
        "partners": [{"id": api.alice_id, "display_name": "Alice", "has_picture": False}],
    }
    wrong = await api.client.post(
        "/api/v1/posts",
        auth=api.bob,
        data={"training_session_id": str(session_id), "jam_id": str(jam_id + 1)},
    )
    assert wrong.status_code == 422
    free = await api.client.post(
        "/api/v1/posts", auth=api.bob, data={"caption": "Hi", "jam_id": str(jam_id)}
    )
    assert free.status_code == 422
    # Kinetix-041: a collaborative Jam post can only be public.
    for visibility in ("FRIENDS", "PRIVATE", "LEAGUE"):
        hidden = await api.client.post(
            "/api/v1/posts",
            auth=api.bob,
            data={
                "training_session_id": str(session_id),
                "jam_id": str(jam_id),
                "visibility": visibility,
            },
        )
        assert hidden.status_code == 422, visibility
        assert hidden.json()["detail"] == "Jam posts are always public"
    shared = await api.client.post(
        "/api/v1/posts",
        auth=api.bob,
        data={
            "training_session_id": str(session_id),
            "jam_id": str(jam_id),
            "visibility": "PUBLIC",
        },
    )
    assert shared.json()["visibility"] == "PUBLIC"
    assert shared.status_code == 201, shared.text
    seen = (await api.client.get(f"/api/v1/posts/{shared.json()['id']}", auth=api.alice)).json()
    assert seen["workout"]["jam"]["partners"][0]["id"] == api.alice_id

    # Without choosing it, the post does not say who the workout was done with.
    await api.client.delete(f"/api/v1/posts/{shared.json()['id']}", auth=api.bob)
    plain = await api.client.post(
        "/api/v1/posts", auth=api.bob, data={"training_session_id": str(session_id)}
    )
    assert plain.status_code == 201
    assert plain.json()["workout"]["jam"] is None


class LiveSocket:
    """Minimal ASGI WebSocket client: httpx's test transport only speaks HTTP."""

    def __init__(self, app, path):
        self.app, self.path = app, path
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.outbox: asyncio.Queue = asyncio.Queue()

    async def __aenter__(self):
        scope = {
            "type": "websocket",
            "asgi": {"version": "3.0"},
            "scheme": "ws",
            "path": self.path,
            "raw_path": self.path.encode(),
            "root_path": "",
            "query_string": b"",
            "headers": [(b"host", b"test")],
            "subprotocols": [],
            "client": ("test", 1),
            "server": ("test", 80),
        }
        await self.inbox.put({"type": "websocket.connect"})
        self.task = asyncio.create_task(self.app(scope, self.inbox.get, self.outbox.put))
        assert (await self.raw())["type"] == "websocket.accept"
        return self

    async def __aexit__(self, *_):
        await self.inbox.put({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(self.task, 5)

    async def raw(self):
        getter = asyncio.ensure_future(self.outbox.get())
        done, _ = await asyncio.wait(
            {getter, self.task}, timeout=5, return_when=asyncio.FIRST_COMPLETED
        )
        if getter in done:
            return getter.result()
        getter.cancel()
        if self.task in done:
            self.task.result()
        raise TimeoutError

    async def send(self, data):
        await self.inbox.put({"type": "websocket.receive", "text": json.dumps(data)})

    async def receive(self):
        message = await self.raw()
        assert message["type"] == "websocket.send", message
        return json.loads(message["text"])

    async def auth(self, name):
        token = b64encode(f"{name}:password".encode()).decode()
        await self.send({"type": "auth", "authorization": f"Basic {token}"})


async def test_participants_get_each_saved_set_live_over_the_jam_socket(jams_api):
    """Kinetix-038: B sees A's recorded values without refreshing."""
    api = jams_api
    await befriend(api, api.alice, api.alice_id, api.bob, api.bob_id)
    _, created = await created_jam(api)
    jam_id, token = created["jam"]["id"], created["link"]["token"]
    await api.client.post(f"{INVITATIONS}/{token}/join", auth=api.bob)
    live = f"{JAMS}/{jam_id}/live"

    # Credentials are required and only participants are let in.
    async with LiveSocket(api.app, live) as socket:
        await socket.send({"type": "auth", "authorization": "Basic bm9wZTpub3Bl"})
        assert (await socket.raw()) == {"type": "websocket.close", "code": 4401, "reason": ""}
    async with LiveSocket(api.app, live) as socket:
        await socket.send({"type": "hello"})
        assert (await socket.raw())["code"] == 4401
    async with LiveSocket(api.app, live) as socket:
        await socket.auth("carol")
        assert (await socket.raw())["code"] == 4404

    async with LiveSocket(api.app, live) as socket:
        await socket.auth("alice")
        snapshot = await socket.receive()
        assert snapshot["type"] == "snapshot"
        assert snapshot["jam"]["id"] == jam_id
        assert [item["status"] for item in snapshot["progress"]["participants"]] == [
            "joined",
            "joined",
        ]
        await socket.send({"type": "ping"})
        assert await socket.receive() == {"type": "pong"}

        # Bob confirms a set: Alice gets his persisted values, attributed to him.
        key = uuid4()
        path = f"/api/v1/session-drafts/{key}"
        body = draft(api, jam_id)
        body["exercises"][0]["sets"][0].update(reps=10, weight={"value": "40", "unit": "kg"})
        assert (await api.client.put(path, auth=api.bob, json=body)).status_code == 200
        update = await socket.receive()
        assert update["type"] == "participant"
        assert (update["jam_id"], update["participant_id"]) == (jam_id, api.bob_id)
        assert update["client_session_id"] == str(key)
        assert update["participant"]["person"]["id"] == api.bob_id
        assert update["participant"]["status"] == "training"
        assert update["participant"]["exercises"][0]["sets"] == [
            {
                "set_number": 1,
                "reps": 10,
                "weight_kg": "40.00",
                "duration_seconds": None,
                "distance_km": None,
            }
        ]

        # A second set arrives with the actual values too, not only a status.
        body["exercises"][0]["sets"].append(
            {
                "client_id": str(uuid4()),
                "reps": 9,
                "weight": {"value": "42.5", "unit": "kg"},
                "completed": True,
            }
        )
        await api.client.put(path, auth=api.bob, json=body)
        sets = (await socket.receive())["participant"]["exercises"][0]["sets"]
        assert [(value["reps"], value["weight_kg"]) for value in sets] == [
            (10, "40.00"),
            (9, "42.50"),
        ]

        # Alice's own solo workout is not part of the Jam and sends nothing.
        await api.client.put(
            f"/api/v1/session-drafts/{uuid4()}", auth=api.alice, json=draft(api, None)
        )
        finished = await api.client.post(
            path + "/finish", auth=api.bob, json={"ended_at": "2026-12-03T10:30:00Z"}
        )
        update = await socket.receive()
        assert update["participant_id"] == api.bob_id
        assert update["session_id"] == finished.json()["id"]
        assert update["participant"]["status"] == "finished"

        await api.client.post(f"{JAMS}/{jam_id}/end", auth=api.alice)
        ended = await socket.receive()
        assert ended["type"] == "jam"
        assert ended["jam"]["is_open"] is False
    assert api.app.state.jam_hub.subscriber_count(jam_id) == 0


async def test_a_reconnecting_participant_reloads_the_persisted_jam(jams_api):
    """Changes made while a socket was closed show up in the next snapshot."""
    api = jams_api
    await befriend(api, api.alice, api.alice_id, api.bob, api.bob_id)
    _, created = await created_jam(api)
    jam_id, token = created["jam"]["id"], created["link"]["token"]
    live = f"{JAMS}/{jam_id}/live"
    async with LiveSocket(api.app, live) as socket:
        await socket.auth("alice")
        assert len((await socket.receive())["progress"]["participants"]) == 1
    # Bob joins and trains while Alice is disconnected.
    await api.client.post(f"{INVITATIONS}/{token}/join", auth=api.bob)
    await api.client.put(f"/api/v1/session-drafts/{uuid4()}", auth=api.bob, json=draft(api, jam_id))
    async with LiveSocket(api.app, live) as socket:
        await socket.auth("alice")
        snapshot = await socket.receive()
    bob = snapshot["progress"]["participants"][1]
    assert (bob["person"]["id"], bob["status"]) == (api.bob_id, "training")
    assert bob["exercises"][0]["sets"][0]["reps"] == 8


async def test_any_participant_ends_the_jam_for_everyone(jams_api):
    """Kinetix-043: B, who did not create the Jam, ends it while A is still training."""
    api = jams_api
    await befriend(api, api.alice, api.alice_id, api.bob, api.bob_id)
    await befriend(api, api.alice, api.alice_id, api.carol, api.carol_id)
    _, created = await created_jam(api)
    jam_id, token = created["jam"]["id"], created["link"]["token"]
    await api.client.post(f"{INVITATIONS}/{token}/join", auth=api.bob)
    end = f"{JAMS}/{jam_id}/end"

    # Alice is mid-workout with one confirmed set.
    path = f"/api/v1/session-drafts/{uuid4()}"
    body = draft(api, jam_id)
    assert (await api.client.put(path, auth=api.alice, json=body)).status_code == 200

    # Carol is a friend but not a participant: she cannot end it.
    assert (await api.client.post(end, auth=api.carol)).status_code == 404

    async with LiveSocket(api.app, f"{JAMS}/{jam_id}/live") as socket:
        await socket.auth("alice")
        assert (await socket.receive())["jam"]["is_open"] is True
        ended = await api.client.post(end, auth=api.bob)
        assert ended.status_code == 200, ended.text
        assert ended.json()["is_open"] is False
        assert ended.json()["ended_by"]["id"] == api.bob_id
        # Alice is told live that the Jam ended, and by whom.
        pushed = await socket.receive()
        assert pushed["type"] == "jam"
        assert pushed["jam"]["is_open"] is False
        assert pushed["jam"]["ended_by"]["display_name"] == "Bob"

    # Ending again changes nothing: the first end is kept.
    again = await api.client.post(end, auth=api.alice)
    assert again.status_code == 200
    assert again.json()["ended_by"]["id"] == api.bob_id
    assert again.json()["ended_at"] == ended.json()["ended_at"]

    # Nobody joins or starts the workout any more.
    assert (await api.client.post(f"{INVITATIONS}/{token}/join", auth=api.carol)).status_code == 410
    assert (await api.client.get(f"{JAMS}/{jam_id}/workout", auth=api.bob)).status_code == 410
    fresh = await api.client.put(
        f"/api/v1/session-drafts/{uuid4()}", auth=api.bob, json=draft(api, jam_id)
    )
    assert fresh.status_code == 422

    # DEC-06 (provisional): Alice keeps her unfinished workout, adds a set and finishes it.
    progress = (await api.client.get(f"{JAMS}/{jam_id}/progress", auth=api.bob)).json()
    statuses = {item["person"]["id"]: item["status"] for item in progress["participants"]}
    assert statuses == {api.alice_id: "training", api.bob_id: "joined"}
    body["exercises"][0]["sets"].append(
        {
            "client_id": str(uuid4()),
            "reps": 6,
            "weight": {"value": "70", "unit": "kg"},
            "completed": True,
        }
    )
    assert (await api.client.put(path, auth=api.alice, json=body)).status_code == 200
    finished = await api.client.post(
        path + "/finish", auth=api.alice, json={"ended_at": "2026-12-03T10:30:00Z"}
    )
    assert finished.status_code in (200, 201), finished.text
    detail = (await api.client.get(f"{JAMS}/{jam_id}", auth=api.alice)).json()
    assert detail["my_session_id"] == finished.json()["id"]
    # Nothing was generated for Bob, who never trained.
    progress = (await api.client.get(f"{JAMS}/{jam_id}/progress", auth=api.alice)).json()
    bob = next(item for item in progress["participants"] if item["person"]["id"] == api.bob_id)
    assert (bob["status"], bob["exercises"]) == ("joined", [])
    assert (await api.client.get("/api/v1/sessions", auth=api.bob)).json()["items"] == []


async def finish_in_jam(api, auth, jam_id, reps):
    path = f"/api/v1/session-drafts/{uuid4()}"
    body = draft(api, jam_id)
    body["exercises"][0]["sets"][0]["reps"] = reps
    assert (await api.client.put(path, auth=auth, json=body)).status_code == 200
    finished = await api.client.post(
        path + "/finish", auth=auth, json={"ended_at": "2026-12-03T10:30:00Z"}
    )
    assert finished.status_code in (200, 201), finished.text
    return finished.json()["id"]


async def test_the_jam_closes_by_itself_when_everyone_has_finished(jams_api):
    api = jams_api
    await befriend(api, api.alice, api.alice_id, api.bob, api.bob_id)
    # Alone in a Jam, finishing does not close it: friends may still join.
    _, solo = await created_jam(api)
    await finish_in_jam(api, api.alice, solo["jam"]["id"], reps=5)
    assert (await api.client.get(f"{JAMS}/{solo['jam']['id']}", auth=api.alice)).json()["is_open"]

    _, created = await created_jam(api)
    jam_id, token = created["jam"]["id"], created["link"]["token"]
    await api.client.post(f"{INVITATIONS}/{token}/join", auth=api.bob)
    await finish_in_jam(api, api.alice, jam_id, reps=10)
    detail = (await api.client.get(f"{JAMS}/{jam_id}", auth=api.bob)).json()
    assert (detail["is_open"], detail["end_reason"]) == (True, None)

    async with LiveSocket(api.app, f"{JAMS}/{jam_id}/live") as socket:
        await socket.auth("alice")
        await socket.receive()
        await finish_in_jam(api, api.bob, jam_id, reps=8)
        # Bob's saved draft and his finish, then the Jam closing.
        assert [(await socket.receive())["type"] for _ in range(2)] == [
            "participant",
            "participant",
        ]
        closed = await socket.receive()
        assert closed["type"] == "jam"
        assert closed["jam"]["is_open"] is False
        assert closed["jam"]["end_reason"] == "everyone_finished"
        assert closed["jam"]["ended_by"] is None
    detail = (await api.client.get(f"{JAMS}/{jam_id}", auth=api.alice)).json()
    assert (detail["is_open"], detail["end_reason"]) == (False, "everyone_finished")


async def test_a_collaborative_post_shows_each_participants_own_workout(jams_api):
    api = jams_api
    await befriend(api, api.alice, api.alice_id, api.bob, api.bob_id)
    await befriend(api, api.alice, api.alice_id, api.carol, api.carol_id)
    _, created = await created_jam(api)
    jam_id, token = created["jam"]["id"], created["link"]["token"]
    for auth in (api.bob, api.carol):
        await api.client.post(f"{INVITATIONS}/{token}/join", auth=auth)
    alice_session = await finish_in_jam(api, api.alice, jam_id, reps=10)
    bob_session = await finish_in_jam(api, api.bob, jam_id, reps=12)
    # Carol joined but never trained: she is left out, nothing is made up for her.

    shared = await api.client.post(
        "/api/v1/posts",
        auth=api.bob,
        data={"training_session_id": str(bob_session), "jam_id": str(jam_id)},
    )
    assert shared.status_code == 201, shared.text
    post_id = shared.json()["id"]
    response = await api.client.get(
        f"/api/v1/posts/{post_id}/collaborator-workouts", auth=api.carol
    )
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    # The author's workout comes first.
    assert [(item["person"]["id"], item["is_author"]) for item in items] == [
        (api.bob_id, True),
        (api.alice_id, False),
    ]
    assert [item["workout"]["session_id"] for item in items] == [bob_session, alice_session]
    assert [item["workout"]["detailed_exercises"][0]["sets"][0]["reps"] for item in items] == [
        12,
        10,
    ]

    # Posts that do not show the workout was done together have no collaborators.
    await api.client.delete(f"/api/v1/posts/{post_id}", auth=api.bob)
    plain = await api.client.post(
        "/api/v1/posts", auth=api.bob, data={"training_session_id": str(bob_session)}
    )
    missing = await api.client.get(
        f"/api/v1/posts/{plain.json()['id']}/collaborator-workouts", auth=api.alice
    )
    assert missing.status_code == 404


async def finish_workout(api, auth, jam_id, reps):
    """Finish a workout through the ordinary draft flow, optionally inside a Jam."""
    body = draft(api, jam_id)
    body["exercises"][0]["sets"][0]["reps"] = reps
    if jam_id is None:
        del body["jam_id"]
    path = f"/api/v1/session-drafts/{uuid4()}"
    saved = await api.client.put(path, auth=auth, json=body)
    assert saved.status_code in (200, 201), saved.text
    finished = await api.client.post(
        path + "/finish", auth=auth, json={"ended_at": "2026-12-03T10:30:00Z"}
    )
    assert finished.status_code in (200, 201), finished.text
    return finished.json()["id"]


async def history(api, auth):
    response = await api.client.get("/api/v1/sessions", auth=auth)
    assert response.status_code == 200, response.text
    return response.json()["items"]


async def test_each_participant_keeps_their_jam_workout_in_their_own_history(jams_api):
    """Kinetix-039: a Jam workout is the participant's ordinary workout record."""
    api = jams_api
    await befriend(api, api.alice, api.alice_id, api.bob, api.bob_id)
    _, created = await created_jam(api)
    jam_id, token = created["jam"]["id"], created["link"]["token"]
    await api.client.post(f"{INVITATIONS}/{token}/join", auth=api.bob)

    alice_session = await finish_workout(api, api.alice, jam_id, reps=10)
    bob_session = await finish_workout(api, api.bob, jam_id, reps=8)

    # Each history lists only the owner's own record, with their own sets.
    alice_items = await history(api, api.alice)
    bob_items = await history(api, api.bob)
    assert [item["id"] for item in alice_items] == [alice_session]
    assert [item["id"] for item in bob_items] == [bob_session]
    assert alice_items[0]["total_reps"] == 10
    assert bob_items[0]["total_reps"] == 8
    other = await api.client.get(f"/api/v1/sessions/{alice_session}", auth=api.bob)
    assert other.status_code == 404

    # The Jam links those same records; it does not copy them.
    detail = (await api.client.get(f"{JAMS}/{jam_id}", auth=api.bob)).json()
    assert detail["my_session_id"] == bob_session

    # Ending the Jam leaves both workouts in place.
    ended = await api.client.post(f"{JAMS}/{jam_id}/end", auth=api.alice)
    assert ended.status_code == 200, ended.text
    assert [item["id"] for item in await history(api, api.alice)] == [alice_session]
    kept = await api.client.get(f"/api/v1/sessions/{bob_session}", auth=api.bob)
    assert kept.status_code == 200, kept.text
    assert kept.json()["state"] == "completed"
    assert kept.json()["exercises"][0]["sets"][0]["reps"] == 8

    # A Jam workout has the same shape as a workout done alone, and both are listed.
    solo_session = await finish_workout(api, api.bob, None, reps=5)
    solo = (await api.client.get(f"/api/v1/sessions/{solo_session}", auth=api.bob)).json()
    assert set(solo) == set(kept.json())
    assert {item["id"] for item in await history(api, api.bob)} == {bob_session, solo_session}


def results_draft(api, jam_id, kg, reps):
    body = draft(api, jam_id)
    body["exercises"][0]["sets"][0].update(reps=reps, weight={"value": str(kg), "unit": "kg"})
    return body


async def test_each_participant_records_their_own_results(jams_api):
    """Kinetix-037: A records 40 kg x 10 and B records 30 kg x 12 in the same Jam."""
    api = jams_api
    await befriend(api, api.alice, api.alice_id, api.bob, api.bob_id)
    _, created = await created_jam(api)
    jam_id, token = created["jam"]["id"], created["link"]["token"]
    await api.client.post(f"{INVITATIONS}/{token}/join", auth=api.bob)
    progress = f"{JAMS}/{jam_id}/progress"

    def results(body):
        return {
            item["person"]["id"]: [
                (value["weight_kg"], value["reps"])
                for entry in item["exercises"]
                for value in entry["sets"]
            ]
            for item in body["participants"]
        }

    # Both save through the ordinary draft operations, even with the same client ID:
    # drafts belong to the authenticated user, so B cannot write into A's workout.
    path = f"/api/v1/session-drafts/{uuid4()}"
    saved = await api.client.put(path, auth=api.alice, json=results_draft(api, jam_id, 40, 10))
    assert saved.status_code == 200, saved.text
    saved = await api.client.put(path, auth=api.bob, json=results_draft(api, jam_id, 30, 12))
    assert saved.status_code == 200, saved.text
    expected = {api.alice_id: [("40.00", 10)], api.bob_id: [("30.00", 12)]}
    for viewer in (api.alice, api.bob):
        assert results((await api.client.get(progress, auth=viewer)).json()) == expected

    finished = {}
    for name, auth in (("alice", api.alice), ("bob", api.bob)):
        response = await api.client.post(
            path + "/finish", auth=auth, json={"ended_at": "2026-12-03T10:30:00Z"}
        )
        assert response.status_code in (200, 201), response.text
        finished[name] = response.json()["id"]
    assert finished["alice"] != finished["bob"]
    assert results((await api.client.get(progress, auth=api.bob)).json()) == expected

    # Each history keeps only the owner's own performance; nothing is copied to the other.
    for name, auth, (kg, reps) in (
        ("alice", api.alice, ("40.00", 10)),
        ("bob", api.bob, ("30.00", 12)),
    ):
        items = (await api.client.get("/api/v1/sessions", auth=auth)).json()["items"]
        assert [item["id"] for item in items] == [finished[name]]
        workout = (await api.client.get(f"/api/v1/sessions/{finished[name]}", auth=auth)).json()
        recorded = workout["exercises"][0]["sets"]
        assert len(recorded) == 1
        assert recorded[0]["reps"] == reps
        assert recorded[0]["weight"] == {"value": kg, "unit": "kg"}
