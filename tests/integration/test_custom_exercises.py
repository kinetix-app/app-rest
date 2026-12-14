"""Integration tests for custom exercises CRUD, private pictures, origin filtering and isolation."""

import io
import json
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
from azure.core.exceptions import ResourceNotFoundError
from PIL import Image
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.features.training.models import exercise, saved_custom_exercise
from app.main import create_app

pytestmark = [pytest.mark.integration, pytest.mark.anyio]


class MemoryBlobStorage:
    def __init__(self) -> None:
        self.blobs: dict[str, bytes] = {}
        self.fail_uploads = False

    async def upload_profile_picture(self, name: str, data: bytes) -> None:
        if self.fail_uploads:
            raise OSError("Storage unavailable")
        self.blobs[name] = data

    async def read_profile_picture(self, name: str) -> bytes:
        if name not in self.blobs:
            raise ResourceNotFoundError("Not found")
        return self.blobs[name]

    async def delete_profile_picture(self, name: str) -> None:
        self.blobs.pop(name, None)

    async def close(self) -> None:
        return None


def png_bytes(color: tuple[int, int, int] = (20, 120, 220)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (32, 32), color).save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.fixture
async def custom_exercise_api(integration_url):
    schema = "custom_ex_" + uuid4().hex
    admin = create_async_engine(integration_url)
    engine = create_async_engine(
        integration_url, connect_args={"options": f"-csearch_path={schema}"}
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    storage = MemoryBlobStorage()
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
            basic_auth_users={"alice": SecretStr("password"), "bob": SecretStr("password")},
            database_url=SecretStr(integration_url.render_as_string(hide_password=False)),
        )
        app = create_app(settings)
        async with LifespanManager(app):
            app.state.session_factory = sessions
            app.state.blob_storage = storage
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                alice = httpx.BasicAuth("alice", "password")
                bob = httpx.BasicAuth("bob", "password")
                await client.get("/api/v1/me", auth=alice)
                await client.get("/api/v1/me", auth=bob)
                async with sessions.begin() as session:
                    catalogue_id = await session.scalar(
                        exercise.insert()
                        .values(
                            name="Catalogue Bench Press",
                            activity_type="gym",
                            source="ascend_edb_v2",
                            external_id="exr_bench",
                            imported_at=datetime.now(UTC),
                            body_parts=["CHEST"],
                            image_url="https://media.example/bench.jpg",
                        )
                        .returning(exercise.c.id)
                    )
                yield SimpleNamespace(
                    client=client,
                    alice=alice,
                    bob=bob,
                    storage=storage,
                    catalogue_id=catalogue_id,
                    sessions=sessions,
                )
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(sa.text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await admin.dispose()


async def test_create_list_origin_filter_and_account_isolation(custom_exercise_api):
    api = custom_exercise_api
    create_resp = await api.client.post(
        "/api/v1/exercises",
        auth=api.alice,
        files={
            "content": (
                None,
                json.dumps(
                    {
                        "name": "Bulgarian Split Squat",
                        "overview": "Single-leg quad and glute builder.",
                        "activity_type": "gym",
                        "body_parts": ["THIGHS", "HIPS"],
                    }
                ),
            ),
            "file": ("squat.png", png_bytes(), "image/png"),
        },
    )
    assert create_resp.status_code == 201, create_resp.text
    created = create_resp.json()
    assert created["name"] == "Bulgarian Split Squat"
    assert created["overview"] == "Single-leg quad and glute builder."
    assert created["activity_type"] == "gym"
    assert created["body_parts"] == ["THIGHS", "HIPS"]
    assert created["is_custom"] is True
    assert created["image_url"].startswith(f"/api/v1/exercises/{created['id']}/picture?v=")

    # Owner can load private WebP image; another account gets 404.
    owner_img = await api.client.get(created["image_url"], auth=api.alice)
    assert owner_img.status_code == 200
    assert owner_img.headers["content-type"] == "image/webp"
    assert owner_img.content[:4] == b"RIFF"

    bob_img = await api.client.get(created["image_url"], auth=api.bob)
    assert bob_img.status_code == 404
    bob_detail = await api.client.get(f"/api/v1/exercises/{created['id']}", auth=api.bob)
    assert bob_detail.status_code == 404

    # Origin filtering for Alice.
    all_items = (await api.client.get("/api/v1/exercises", auth=api.alice)).json()["items"]
    assert {item["name"]: item["is_custom"] for item in all_items} == {
        "Catalogue Bench Press": False,
        "Bulgarian Split Squat": True,
    }
    custom_only = (await api.client.get("/api/v1/exercises?origin=custom", auth=api.alice)).json()[
        "items"
    ]
    assert [item["id"] for item in custom_only] == [created["id"]]
    catalogue_only = (
        await api.client.get("/api/v1/exercises?origin=catalogue", auth=api.alice)
    ).json()["items"]
    assert [item["id"] for item in catalogue_only] == [api.catalogue_id]

    # Bob never sees Alice's custom exercise.
    bob_items = (await api.client.get("/api/v1/exercises", auth=api.bob)).json()["items"]
    assert [item["id"] for item in bob_items] == [api.catalogue_id]
    bob_custom = (await api.client.get("/api/v1/exercises?origin=custom", auth=api.bob)).json()[
        "items"
    ]
    assert bob_custom == []


async def test_update_and_delete_custom_exercise_with_picture_cleanup(custom_exercise_api):
    api = custom_exercise_api
    created = (
        await api.client.post(
            "/api/v1/exercises",
            auth=api.alice,
            files={
                "content": (
                    None,
                    json.dumps(
                        {
                            "name": "Rowing Sprint",
                            "activity_type": "cardio",
                            "overview": "Indoor erg sprint",
                        }
                    ),
                ),
                "file": ("row.png", png_bytes((10, 200, 30)), "image/png"),
            },
        )
    ).json()
    ex_id = created["id"]
    assert len(api.storage.blobs) == 1
    first_blob = next(iter(api.storage.blobs))

    # Bob cannot edit or delete Alice's custom exercise;
    # Alice cannot edit or delete a seeded catalogue exercise.
    assert (
        await api.client.patch(f"/api/v1/exercises/{ex_id}", auth=api.bob, json={"name": "Hijack"})
    ).status_code == 404
    assert (await api.client.delete(f"/api/v1/exercises/{ex_id}", auth=api.bob)).status_code == 404
    assert (
        await api.client.patch(
            f"/api/v1/exercises/{api.catalogue_id}", auth=api.alice, json={"name": "Hack"}
        )
    ).status_code == 404
    assert (
        await api.client.delete(f"/api/v1/exercises/{api.catalogue_id}", auth=api.alice)
    ).status_code == 404

    # Replace picture and update metadata.
    updated_resp = await api.client.patch(
        f"/api/v1/exercises/{ex_id}",
        auth=api.alice,
        files={
            "content": (
                None,
                json.dumps(
                    {
                        "name": "Assault Bike",
                        "overview": "Updated overview",
                        "activity_type": "gym",
                        "body_parts": ["CARDIO"],
                    }
                ),
            ),
            "file": ("bike.png", png_bytes((200, 10, 10)), "image/png"),
        },
    )
    assert updated_resp.status_code == 200, updated_resp.text
    updated = updated_resp.json()
    assert updated["name"] == "Assault Bike"
    assert updated["activity_type"] == "gym"
    assert updated["image_url"] != created["image_url"]
    assert first_blob not in api.storage.blobs
    assert len(api.storage.blobs) == 1

    # Remove picture explicitly.
    no_pic_resp = await api.client.patch(
        f"/api/v1/exercises/{ex_id}",
        auth=api.alice,
        json={"remove_picture": True, "overview": ""},
    )
    assert no_pic_resp.status_code == 200
    no_pic = no_pic_resp.json()
    assert no_pic["image_url"] is None
    assert no_pic["overview"] is None
    assert len(api.storage.blobs) == 0

    # Delete custom exercise.
    del_resp = await api.client.delete(f"/api/v1/exercises/{ex_id}", auth=api.alice)
    assert del_resp.status_code == 204
    # Idempotent repeat delete succeeds.
    assert (
        await api.client.delete(f"/api/v1/exercises/{ex_id}", auth=api.alice)
    ).status_code == 204
    assert (await api.client.get(f"/api/v1/exercises/{ex_id}", auth=api.alice)).status_code == 404


async def test_custom_exercise_usage_in_routines_sessions_and_conflicts(custom_exercise_api):
    api = custom_exercise_api
    created = (
        await api.client.post(
            "/api/v1/exercises",
            auth=api.alice,
            files={
                "content": (
                    None,
                    json.dumps(
                        {
                            "name": "Custom Deadbug",
                            "activity_type": "gym",
                            "body_parts": ["WAIST"],
                        }
                    ),
                ),
                "file": ("deadbug.png", png_bytes(), "image/png"),
            },
        )
    ).json()
    ex_id = created["id"]

    # Bookmark works on custom exercises.
    bm = await api.client.put(f"/api/v1/exercises/{ex_id}/bookmark", auth=api.alice)
    assert bm.status_code == 200
    assert bm.json() == {"exercise_id": ex_id, "bookmarked": True}

    # Add to a routine.
    routine_resp = await api.client.post(
        "/api/v1/routines",
        auth=api.alice,
        json={
            "name": "Core Day",
            "exercises": [
                {
                    "exercise_id": ex_id,
                    "sets": [{"reps": 12, "weight": {"value": "10", "unit": "kg"}}],
                }
            ],
        },
    )
    assert routine_resp.status_code == 201, routine_resp.text
    routine_data = routine_resp.json()
    assert routine_data["exercises"][0]["exercise"]["is_custom"] is True
    assert routine_data["exercises"][0]["exercise"]["image_url"] == created["image_url"]

    # Cannot delete or change activity_type while used in an active routine.
    assert (
        await api.client.delete(f"/api/v1/exercises/{ex_id}", auth=api.alice)
    ).status_code == 409
    assert (
        await api.client.patch(
            f"/api/v1/exercises/{ex_id}", auth=api.alice, json={"activity_type": "cardio"}
        )
    ).status_code == 409

    # Log a completed session with the custom exercise.
    started = datetime.now(UTC) - timedelta(minutes=20)
    ended = datetime.now(UTC)
    session_resp = await api.client.post(
        "/api/v1/sessions",
        auth=api.alice,
        json={
            "client_session_id": str(uuid4()),
            "routine_id": routine_data["id"],
            "started_at": started.isoformat(),
            "ended_at": ended.isoformat(),
            "exercises": [
                {
                    "exercise_id": ex_id,
                    "sets": [{"reps": 10, "weight": {"value": "15", "unit": "kg"}}],
                }
            ],
        },
    )
    assert session_resp.status_code == 201, session_resp.text
    session_data = session_resp.json()
    assert session_data["exercises"][0]["exercise"]["is_custom"] is True

    # Share workout as PUBLIC post: Bob sees Alice's exercise picture URL in workout detail.
    post_resp = await api.client.post(
        "/api/v1/posts",
        auth=api.alice,
        data={
            "training_session_id": str(session_data["id"]),
            "text": "Core workout",
            "visibility": "PUBLIC",
        },
    )
    assert post_resp.status_code == 201, post_resp.text
    post_id = post_resp.json()["id"]

    alice_post_workout = (
        await api.client.get(f"/api/v1/posts/{post_id}/workout", auth=api.alice)
    ).json()
    assert alice_post_workout["detailed_exercises"][0]["image_url"] == created["image_url"]

    bob_post_workout = (
        await api.client.get(f"/api/v1/posts/{post_id}/workout", auth=api.bob)
    ).json()
    assert bob_post_workout["detailed_exercises"][0]["image_url"] == created["image_url"]

    # After deleting the routine, deleting the custom exercise succeeds
    # while completed session history remains intact.
    assert (
        await api.client.delete(f"/api/v1/routines/{routine_data['id']}", auth=api.alice)
    ).status_code == 204
    assert (
        await api.client.delete(f"/api/v1/exercises/{ex_id}", auth=api.alice)
    ).status_code == 204
    # Completed session still loads cleanly!
    saved_session = await api.client.get(f"/api/v1/sessions/{session_data['id']}", auth=api.alice)
    assert saved_session.status_code == 200
    assert saved_session.json()["exercises"][0]["exercise"]["name"] == "Custom Deadbug"
    assert saved_session.json()["exercises"][0]["exercise"]["image_url"] is None


async def test_custom_exercise_error_paths_and_active_draft_guard(custom_exercise_api):
    api = custom_exercise_api
    # Create without picture, then verify GET picture returns 404.
    created = (
        await api.client.post(
            "/api/v1/exercises",
            auth=api.alice,
            json={"name": "Custom Lunge", "activity_type": "gym"},
        )
    ).json()
    ex_id = created["id"]
    assert (
        await api.client.get(f"/api/v1/exercises/{ex_id}/picture", auth=api.alice)
    ).status_code == 404

    # Invalid image (422) and unsupported image type (415).
    bad_img = await api.client.post(
        "/api/v1/exercises",
        auth=api.alice,
        files={
            "content": (None, json.dumps({"name": "Bad Img", "activity_type": "gym"})),
            "file": ("bad.png", b"not-an-image", "image/png"),
        },
    )
    assert bad_img.status_code == 422
    svg_img = await api.client.patch(
        f"/api/v1/exercises/{ex_id}",
        auth=api.alice,
        files={"file": ("bad.svg", b"<svg/>", "image/svg+xml")},
    )
    assert svg_img.status_code == 415

    # Storage failure returns 503 on create and patch without persisting partial state.
    api.storage.fail_uploads = True
    try:
        storage_fail = await api.client.post(
            "/api/v1/exercises",
            auth=api.alice,
            files={
                "content": (None, json.dumps({"name": "No Storage", "activity_type": "gym"})),
                "file": ("ok.png", png_bytes(), "image/png"),
            },
        )
        assert storage_fail.status_code == 503
        patch_fail = await api.client.patch(
            f"/api/v1/exercises/{ex_id}",
            auth=api.alice,
            files={"file": ("ok.png", png_bytes(), "image/png")},
        )
        assert patch_fail.status_code == 503
    finally:
        api.storage.fail_uploads = False

    # Active session draft blocks deletion and activity_type changes.
    draft_id = str(uuid4())
    draft_resp = await api.client.put(
        f"/api/v1/session-drafts/{draft_id}",
        auth=api.alice,
        json={
            "routine_id": None,
            "name": "Live Draft",
            "started_at": datetime.now(UTC).isoformat(),
            "exercises": [
                {
                    "client_id": str(uuid4()),
                    "exercise_id": ex_id,
                    "sets": [],
                }
            ],
        },
    )
    assert draft_resp.status_code == 200, draft_resp.text
    assert (
        await api.client.delete(f"/api/v1/exercises/{ex_id}", auth=api.alice)
    ).status_code == 409
    assert (
        await api.client.patch(
            f"/api/v1/exercises/{ex_id}", auth=api.alice, json={"activity_type": "cardio"}
        )
    ).status_code == 409

    # Discarding the draft allows deletion.
    assert (
        await api.client.delete(f"/api/v1/session-drafts/{draft_id}", auth=api.alice)
    ).status_code == 204
    assert (
        await api.client.delete(f"/api/v1/exercises/{ex_id}", auth=api.alice)
    ).status_code == 204


async def test_shared_post_custom_exercise_detail_picture_and_save(custom_exercise_api):
    api = custom_exercise_api
    alice_id = (await api.client.get("/api/v1/me", auth=api.alice)).json()["id"]
    await api.client.patch(
        "/api/v1/me/profile", auth=api.alice, json={"display_name": "Alice Coach"}
    )
    public_ex = (
        await api.client.post(
            "/api/v1/exercises",
            auth=api.alice,
            files={
                "content": (
                    None,
                    json.dumps({"name": "Alice Shared Move", "activity_type": "gym"}),
                ),
                "file": ("move.png", png_bytes(), "image/png"),
            },
        )
    ).json()
    private_ex = (
        await api.client.post(
            "/api/v1/exercises",
            auth=api.alice,
            files={
                "content": (
                    None,
                    json.dumps({"name": "Alice Private Move", "activity_type": "gym"}),
                ),
                "file": ("priv.png", png_bytes(), "image/png"),
            },
        )
    ).json()
    bob_ex = (
        await api.client.post(
            "/api/v1/exercises",
            auth=api.bob,
            json={"name": "Bob Own Move", "activity_type": "gym"},
        )
    ).json()

    async def _log_and_share(ex_id: int, visibility: str) -> int:
        now = datetime.now(UTC)
        sess = (
            await api.client.post(
                "/api/v1/sessions",
                auth=api.alice,
                json={
                    "client_session_id": str(uuid4()),
                    "started_at": (now - timedelta(minutes=20)).isoformat(),
                    "ended_at": now.isoformat(),
                    "exercises": [
                        {"exercise_id": ex_id, "sets": [{"reps": 10, "weight_kg": "20"}]}
                    ],
                },
            )
        ).json()
        post_resp = await api.client.post(
            "/api/v1/posts",
            auth=api.alice,
            data={
                "training_session_id": str(sess["id"]),
                "text": f"{visibility} workout",
                "visibility": visibility,
            },
        )
        assert post_resp.status_code == 201, post_resp.text
        return post_resp.json()["id"]

    public_post_id = await _log_and_share(public_ex["id"], "PUBLIC")
    await _log_and_share(private_ex["id"], "PRIVATE")

    # Creator sees is_creator=True and creator=None.
    alice_detail = (
        await api.client.get(f"/api/v1/exercises/{public_ex['id']}", auth=api.alice)
    ).json()
    assert alice_detail["is_creator"] is True
    assert alice_detail["creator"] is None

    # Viewer sees visible post exercise detail with creator info and can fetch picture.
    bob_detail_resp = await api.client.get(f"/api/v1/exercises/{public_ex['id']}", auth=api.bob)
    assert bob_detail_resp.status_code == 200, bob_detail_resp.text
    bob_detail = bob_detail_resp.json()
    assert bob_detail["is_creator"] is False
    assert bob_detail["creator"] == {"id": alice_id, "display_name": "Alice Coach"}
    bob_pic = await api.client.get(f"/api/v1/exercises/{public_ex['id']}/picture", auth=api.bob)
    assert bob_pic.status_code == 200
    assert bob_pic.headers["content-type"] == "image/webp"
    assert bob_pic.content.startswith(b"RIFF")

    # Private post exercise detail and picture remain hidden (404).
    assert (
        await api.client.get(f"/api/v1/exercises/{private_ex['id']}", auth=api.bob)
    ).status_code == 404
    assert (
        await api.client.get(f"/api/v1/exercises/{private_ex['id']}/picture", auth=api.bob)
    ).status_code == 404

    # Before saving, Bob's exercise list does not include Alice's exercise.
    before_all = [
        item["id"]
        for item in (await api.client.get("/api/v1/exercises", auth=api.bob)).json()["items"]
    ]
    assert before_all == [api.catalogue_id, bob_ex["id"]]

    # Save custom exercises from the shared workout.
    saved_tpl = await api.client.post(
        f"/api/v1/posts/{public_post_id}/workout-template/save-exercises", auth=api.bob
    )
    assert saved_tpl.status_code == 200, saved_tpl.text
    assert saved_tpl.json()["unsaved_custom_exercises"] == []
    assert [x["exercise"]["id"] for x in saved_tpl.json()["exercises"]] == [public_ex["id"]]

    # list_exercises returns system + own + saved; origin=custom returns own + saved.
    after_all = [
        item["id"]
        for item in (await api.client.get("/api/v1/exercises", auth=api.bob)).json()["items"]
    ]
    assert after_all == [api.catalogue_id, public_ex["id"], bob_ex["id"]]
    after_custom = [
        item["id"]
        for item in (
            await api.client.get("/api/v1/exercises", params={"origin": "custom"}, auth=api.bob)
        ).json()["items"]
    ]
    assert after_custom == [public_ex["id"], bob_ex["id"]]

    # Soft-deleting Alice's custom exercise cleans up saved_custom_exercise rows.
    assert (
        await api.client.delete(f"/api/v1/exercises/{public_ex['id']}", auth=api.alice)
    ).status_code == 204
    async with api.sessions() as session:
        remaining = await session.scalar(
            sa.select(sa.func.count())
            .select_from(saved_custom_exercise)
            .where(saved_custom_exercise.c.exercise_id == public_ex["id"])
        )
        assert remaining == 0
    assert (
        await api.client.get(f"/api/v1/exercises/{public_ex['id']}", auth=api.bob)
    ).status_code == 404
    assert (
        await api.client.get(f"/api/v1/exercises/{public_ex['id']}/picture", auth=api.bob)
    ).status_code == 404
