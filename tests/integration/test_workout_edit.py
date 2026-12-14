"""Integration tests for editing completed workouts, posts and league score recalculation."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa

from app.features.accounts.models import Profile
from app.features.leagues import scoring
from app.features.leagues.models import league, league_member, league_score
from app.features.leagues.result_models import league_result
from app.features.leagues.results import close_rounds
from app.features.training.models import (
    exercise,
    routine,
    routine_exercise,
    routine_exercise_set,
    training_session,
)
from tests.integration.test_league_membership import league_api  # noqa: F401, F811

pytestmark = [pytest.mark.integration, pytest.mark.anyio]


async def _seed_exercises(sessions, user_id: int, other_user_id: int) -> dict[str, int]:
    async with sessions.begin() as session:
        bench = await session.scalar(
            exercise.insert()
            .values(user_id=user_id, name="Bench Press", activity_type="gym")
            .returning(exercise.c.id)
        )
        squat = await session.scalar(
            exercise.insert()
            .values(user_id=user_id, name="Back Squat", activity_type="gym")
            .returning(exercise.c.id)
        )
        row = await session.scalar(
            exercise.insert()
            .values(user_id=user_id, name="Barbell Row", activity_type="gym")
            .returning(exercise.c.id)
        )
        run = await session.scalar(
            exercise.insert()
            .values(user_id=user_id, name="Treadmill Run", activity_type="cardio")
            .returning(exercise.c.id)
        )
        bob_private = await session.scalar(
            exercise.insert()
            .values(user_id=other_user_id, name="Bob Secret", activity_type="gym")
            .returning(exercise.c.id)
        )
    return {
        "bench": bench,
        "squat": squat,
        "row": row,
        "run": run,
        "bob_private": bob_private,
    }


async def test_edit_completed_workout_preserves_duration_routine_post_and_updates_stats(
    league_api,  # noqa: F811
):
    client, sessions = league_api
    alice = httpx.BasicAuth("alice", "password")
    bob = httpx.BasicAuth("bob", "password")
    alice_id = (await client.get("/api/v1/me", auth=alice)).json()["id"]
    bob_id = (await client.get("/api/v1/me", auth=bob)).json()["id"]
    ex = await _seed_exercises(sessions, alice_id, bob_id)

    # Create a routine so we can verify editing a completed workout never mutates the routine.
    routine_resp = await client.post(
        "/api/v1/routines",
        json={
            "name": "Strength A",
            "exercises": [
                {"exercise_id": ex["bench"], "sets": [{"reps": 8, "weight_kg": "80.00"}]}
            ],
        },
        auth=alice,
    )
    assert routine_resp.status_code == 201, routine_resp.text
    routine_id = routine_resp.json()["id"]

    started_at = datetime(2026, 11, 18, 10, 0, tzinfo=UTC)
    ended_at = datetime(2026, 11, 18, 11, 0, tzinfo=UTC)
    created = await client.post(
        "/api/v1/sessions",
        json={
            "client_session_id": str(uuid4()),
            "routine_id": routine_id,
            "started_at": started_at.isoformat(),
            "ended_at": ended_at.isoformat(),
            "exercises": [
                {
                    "exercise_id": ex["bench"],
                    "sets": [
                        {"reps": 8, "weight_kg": "80.00"},
                        {"reps": 8, "weight_kg": "80.00"},
                    ],
                },
                {
                    "exercise_id": ex["squat"],
                    "sets": [{"reps": 5, "weight_kg": "100.00"}],
                },
            ],
        },
        auth=alice,
    )
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]

    # Share workout as a public post, then Bob likes and comments on it.
    post_resp = await client.post(
        "/api/v1/posts",
        data={
            "caption": "Morning lift",
            "description": "Felt strong",
            "visibility": "PUBLIC",
            "training_session_id": str(session_id),
        },
        auth=alice,
    )
    assert post_resp.status_code == 201, post_resp.text
    post_id = post_resp.json()["id"]
    assert (await client.put(f"/api/v1/posts/{post_id}/like", auth=bob)).status_code == 200
    comment_resp = await client.post(
        f"/api/v1/posts/{post_id}/comments",
        json={"comment": "Nice work!"},
        auth=bob,
    )
    assert comment_resp.status_code == 201

    # Bob cannot edit Alice's workout.
    bob_patch = await client.patch(
        f"/api/v1/sessions/{session_id}",
        json={
            "title": "Hacked",
            "exercises": [{"exercise_id": ex["bench"], "sets": [{"reps": 1, "weight_kg": "10"}]}],
        },
        auth=bob,
    )
    assert bob_patch.status_code == 404

    # Invalid payloads are rejected with 422 without mutating the workout.
    for bad_payload in (
        {"exercises": []},
        {"exercises": [{"exercise_id": ex["bench"], "sets": []}]},
        {
            "exercises": [
                {"exercise_id": ex["bob_private"], "sets": [{"reps": 5, "weight_kg": "50"}]}
            ]
        },
        {"exercises": [{"exercise_id": ex["run"], "sets": [{"reps": 10, "weight_kg": "20"}]}]},
        {"title": "New", "started_at": (started_at - timedelta(minutes=10)).isoformat()},
        {"title": "New", "ended_at": (ended_at + timedelta(minutes=10)).isoformat()},
    ):
        bad = await client.patch(f"/api/v1/sessions/{session_id}", json=bad_payload, auth=alice)
        assert bad.status_code == 422, (bad_payload, bad.text)

    # Alice edits title, removes squat, reorders/adds row & cardio, modifies bench sets.
    edited = await client.patch(
        f"/api/v1/sessions/{session_id}",
        json={
            "title": "Upper & Cardio",
            "exercises": [
                {
                    "exercise_id": ex["row"],
                    "sets": [{"reps": 10, "weight": {"value": "70", "unit": "kg"}}],
                },
                {
                    "exercise_id": ex["bench"],
                    "sets": [{"reps": 10, "weight_kg": "90.00"}],
                },
                {
                    "exercise_id": ex["run"],
                    "sets": [{"duration_seconds": 900, "distance_km": "2.50"}],
                },
            ],
        },
        auth=alice,
    )
    assert edited.status_code == 200, edited.text
    body = edited.json()
    assert body["id"] == session_id
    assert body["title"] == "Upper & Cardio"
    assert datetime.fromisoformat(body["started_at"]) == started_at
    assert datetime.fromisoformat(body["ended_at"]) == ended_at
    assert body["total_reps"] == 20
    assert body["total_volume_kg"] == "1600.00"
    assert [item["exercise"]["id"] for item in body["exercises"]] == [
        ex["row"],
        ex["bench"],
        ex["run"],
    ]
    assert [item["exercise_order"] for item in body["exercises"]] == [1, 2, 3]
    assert body["exercises"][2]["sets"] == [
        {
            "set_number": 1,
            "reps": None,
            "weight_kg": None,
            "weight": None,
            "duration_seconds": 900,
            "distance_km": "2.50",
        }
    ]

    # Workout was updated in place (no duplicate sessions).
    sessions_list = (await client.get("/api/v1/sessions", auth=alice)).json()["items"]
    assert len(sessions_list) == 1
    assert sessions_list[0]["id"] == session_id

    # Routine template was NOT mutated.
    routine_after = (await client.get(f"/api/v1/routines/{routine_id}", auth=alice)).json()
    assert routine_after["name"] == "Strength A"
    assert [slot["exercise"]["id"] for slot in routine_after["exercises"]] == [ex["bench"]]
    assert routine_after["exercises"][0]["default_sets"][0]["weight_kg"] == "80.000000"
    async with sessions() as db:
        assert await db.scalar(sa.select(sa.func.count()).select_from(routine)) == 1
        assert await db.scalar(sa.select(sa.func.count()).select_from(routine_exercise)) == 1
        assert await db.scalar(sa.select(sa.func.count()).select_from(routine_exercise_set)) == 1

    # Exercise history and evolution reflect updated exercises/sets.
    squat_hist = (await client.get(f"/api/v1/exercises/{ex['squat']}/history", auth=alice)).json()
    assert squat_hist["items"] == []
    bench_evo = (await client.get(f"/api/v1/exercises/{ex['bench']}/evolution", auth=alice)).json()
    assert len(bench_evo["days"]) == 1
    assert bench_evo["days"][0]["weight"] == "90.0"
    assert bench_evo["days"][0]["volume"] == "900.0"

    # Linked post preserves likes/comments and displays updated workout summary & detail.
    post_after = (await client.get(f"/api/v1/posts/{post_id}", auth=bob)).json()
    assert post_after["id"] == post_id
    assert post_after["like_count"] == 1
    assert post_after["comment_count"] == 1
    assert post_after["workout"]["title"] == "Upper & Cardio"
    assert post_after["workout"]["total_volume_kg"] == "1600.00"
    assert post_after["workout"]["exercise_count"] == 3
    post_workout = (await client.get(f"/api/v1/posts/{post_id}/workout", auth=bob)).json()
    assert [item["exercise_id"] for item in post_workout["detailed_exercises"]] == [
        ex["row"],
        ex["bench"],
        ex["run"],
    ]


async def test_edit_recalculates_open_round_and_re_ranks_daily_cap(
    league_api,  # noqa: F811
    monkeypatch,
):
    client, sessions = league_api
    now = datetime(2026, 11, 18, 15, 0, tzinfo=UTC)
    monkeypatch.setattr(scoring, "datetime", SimpleNamespace(now=lambda _tz=None: now))
    alice = httpx.BasicAuth("alice", "password")
    bob = httpx.BasicAuth("bob", "password")
    alice_id = (await client.get("/api/v1/me", auth=alice)).json()["id"]
    bob_id = (await client.get("/api/v1/me", auth=bob)).json()["id"]
    ex = await _seed_exercises(sessions, alice_id, bob_id)

    created_league = (
        await client.post(
            "/api/v1/leagues",
            json={"name": "Daily Cap League", "timezone": "UTC"},
            auth=alice,
        )
    ).json()
    league_id = created_league["id"]
    async with sessions.begin() as db:
        await db.execute(sa.update(Profile).where(Profile.user_id == alice_id).values(weight_kg=80))
        await db.execute(
            league.update()
            .where(league.c.id == league_id)
            .values(created_at=now - timedelta(hours=6))
        )
        await db.execute(
            league_member.update()
            .where(league_member.c.league_id == league_id)
            .values(joined_at=now - timedelta(hours=6))
        )

    # Workout A: 1h, volume 8000 kg -> score = 8000 * 1 / 80 = 100
    res_a = await client.post(
        "/api/v1/sessions",
        json={
            "client_session_id": str(uuid4()),
            "started_at": (now - timedelta(hours=4)).isoformat(),
            "ended_at": (now - timedelta(hours=3)).isoformat(),
            "exercises": [{"exercise_id": ex["bench"], "sets": [{"reps": 100, "weight_kg": "80"}]}],
        },
        auth=alice,
    )
    assert res_a.status_code == 201
    session_a = res_a.json()["id"]
    assert res_a.json()["has_closed_league_round"] is False

    # Workout B on same day: 1h, volume 6400 kg -> score = 80 (pruned by daily_workout_limit=1)
    res_b = await client.post(
        "/api/v1/sessions",
        json={
            "client_session_id": str(uuid4()),
            "started_at": (now - timedelta(hours=2)).isoformat(),
            "ended_at": (now - timedelta(hours=1)).isoformat(),
            "exercises": [{"exercise_id": ex["bench"], "sets": [{"reps": 80, "weight_kg": "80"}]}],
        },
        auth=alice,
    )
    assert res_b.status_code == 201
    session_b = res_b.json()["id"]

    async with sessions() as db:
        rows = (
            await db.execute(
                sa.select(league_score.c.session_id, league_score.c.score).where(
                    league_score.c.league_id == league_id
                )
            )
        ).all()
        assert rows == [(session_a, 100)]

    # Lower Workout A volume to 4000 kg (score 50): Workout B (80) must promote!
    patch_a = await client.patch(
        f"/api/v1/sessions/{session_a}",
        json={
            "exercises": [{"exercise_id": ex["bench"], "sets": [{"reps": 50, "weight_kg": "80"}]}]
        },
        auth=alice,
    )
    assert patch_a.status_code == 200
    async with sessions() as db:
        rows = (
            await db.execute(
                sa.select(league_score.c.session_id, league_score.c.score).where(
                    league_score.c.league_id == league_id
                )
            )
        ).all()
        assert rows == [(session_b, 80)]

    # Raise Workout A volume to 9600 kg (score 120): Workout A takes back the daily slot!
    patch_a2 = await client.patch(
        f"/api/v1/sessions/{session_a}",
        json={
            "exercises": [{"exercise_id": ex["bench"], "sets": [{"reps": 120, "weight_kg": "80"}]}]
        },
        auth=alice,
    )
    assert patch_a2.status_code == 200
    async with sessions() as db:
        rows = (
            await db.execute(
                sa.select(league_score.c.session_id, league_score.c.score).where(
                    league_score.c.league_id == league_id
                )
            )
        ).all()
        assert rows == [(session_a, 120)]

    # Switch Workout A to cardio-only (gym volume = 0 -> ineligible for gym_volume): B promotes!
    patch_cardio = await client.patch(
        f"/api/v1/sessions/{session_a}",
        json={
            "exercises": [
                {"exercise_id": ex["run"], "sets": [{"duration_seconds": 600, "distance_km": "2"}]}
            ]
        },
        auth=alice,
    )
    assert patch_cardio.status_code == 200
    async with sessions() as db:
        rows = (
            await db.execute(
                sa.select(league_score.c.session_id, league_score.c.score).where(
                    league_score.c.league_id == league_id
                )
            )
        ).all()
        assert rows == [(session_b, 80)]


async def test_edit_does_not_recalculate_closed_league_round_and_flags_session(
    league_api,  # noqa: F811
    monkeypatch,
):
    client, sessions = league_api
    week1 = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)
    week2 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(scoring, "datetime", SimpleNamespace(now=lambda _tz=None: week1))

    alice = httpx.BasicAuth("alice", "password")
    bob = httpx.BasicAuth("bob", "password")
    alice_id = (await client.get("/api/v1/me", auth=alice)).json()["id"]
    bob_id = (await client.get("/api/v1/me", auth=bob)).json()["id"]
    ex = await _seed_exercises(sessions, alice_id, bob_id)

    weekly_league = (
        await client.post(
            "/api/v1/leagues",
            json={"name": "Weekly League", "timezone": "UTC", "round_frequency": "weekly"},
            auth=alice,
        )
    ).json()
    monthly_league = (
        await client.post(
            "/api/v1/leagues",
            json={"name": "Monthly League", "timezone": "UTC", "round_frequency": "monthly"},
            auth=alice,
        )
    ).json()
    async with sessions.begin() as db:
        await db.execute(sa.update(Profile).where(Profile.user_id == alice_id).values(weight_kg=80))
        for lid in (weekly_league["id"], monthly_league["id"]):
            await db.execute(
                league.update()
                .where(league.c.id == lid)
                .values(created_at=week1 - timedelta(hours=3))
            )
            await db.execute(
                league_member.update()
                .where(league_member.c.league_id == lid)
                .values(joined_at=week1 - timedelta(hours=3))
            )

    created = await client.post(
        "/api/v1/sessions",
        json={
            "client_session_id": str(uuid4()),
            "started_at": (week1 - timedelta(hours=1)).isoformat(),
            "ended_at": week1.isoformat(),
            "exercises": [{"exercise_id": ex["bench"], "sets": [{"reps": 10, "weight_kg": "80"}]}],
        },
        auth=alice,
    )
    assert created.status_code == 201
    session_id = created.json()["id"]
    assert created.json()["has_closed_league_round"] is False

    # Advance clock to week 2: weekly round closes, monthly round (Nov) stays open!
    monkeypatch.setattr(scoring, "datetime", SimpleNamespace(now=lambda _tz=None: week2))
    async with sessions.begin() as db:
        weekly_row = (
            (await db.execute(sa.select(league).where(league.c.id == weekly_league["id"])))
            .mappings()
            .one()
        )
        await close_rounds(db, weekly_row, week2)

    before_edit = (await client.get(f"/api/v1/sessions/{session_id}", auth=alice)).json()
    assert before_edit["has_closed_league_round"] is True

    # Double the workout volume in week 2.
    edited = await client.patch(
        f"/api/v1/sessions/{session_id}",
        json={
            "exercises": [{"exercise_id": ex["bench"], "sets": [{"reps": 20, "weight_kg": "80"}]}]
        },
        auth=alice,
    )
    assert edited.status_code == 200
    assert edited.json()["total_volume_kg"] == "1600.00"
    assert edited.json()["has_closed_league_round"] is True

    async with sessions() as db:
        scores = dict(
            (
                await db.execute(
                    sa.select(league_score.c.league_id, league_score.c.score).where(
                        league_score.c.session_id == session_id
                    )
                )
            ).all()
        )
        # Closed weekly round stays 10; open monthly round recalculates to 20!
        assert scores[weekly_league["id"]] == 10
        assert scores[monthly_league["id"]] == 20
        closed_snapshot = await db.scalar(
            sa.select(league_result.c.snapshot).where(
                league_result.c.league_id == weekly_league["id"]
            )
        )
        assert closed_snapshot["standings"][0]["score"] == "10"
        snap_volume = await db.scalar(
            sa.select(training_session.c.league_volume_kg_reps).where(
                training_session.c.id == session_id
            )
        )
        assert snap_volume == 1600
