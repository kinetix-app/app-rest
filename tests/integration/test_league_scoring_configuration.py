"""Round scoring configuration, cap selection and formula-specific standings."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.features.accounts.models import Profile
from app.features.leagues import pictures, results, scoring, standings_pages
from app.features.leagues.models import league, league_member, league_score
from app.features.training.models import exercise
from tests.integration.test_league_configuration import parts
from tests.integration.test_league_listing import provision
from tests.integration.test_league_membership import league_api  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.anyio]
LEAGUES = "/api/v1/leagues"
LEGACY = {"formula": "gym_volume", "minimum_workout_minutes": 0, "daily_workout_limit": 1}
COUNT = {"formula": "workout_count", "minimum_workout_minutes": 10, "daily_workout_limit": 2}
MINUTES = {"formula": "training_minutes", "minimum_workout_minutes": 0, "daily_workout_limit": None}


async def test_rules_follow_round_snapshot_and_keep_cumulative_formulas_separate(
    league_api,  # noqa: F811
    monkeypatch,
):
    client, sessions = league_api
    (alice, bob, eve), (owner, admin, _) = await provision(client)
    now = datetime(2026, 11, 15, 20, tzinfo=UTC)
    clock = SimpleNamespace(now=lambda zone: now)
    for module in (scoring, pictures, results, standings_pages):
        monkeypatch.setattr(module, "datetime", clock)

    async def create(name, rules=None):
        payload = {"name": name, "timezone": "America/Los_Angeles"}
        if rules is not None:
            payload["scoring_rules"] = rules
        response = await client.post(LEAGUES + "/configuration", auth=alice, files=parts(payload))
        assert response.status_code == 201, response.text
        assert response.json()["scoring_rules"] == (rules or LEGACY)
        return response.json()["id"]

    league_id = await create("Configurable")
    other_id = await create("Elapsed minutes", MINUTES)
    path = f"{LEAGUES}/{league_id}"
    other_path = f"{LEAGUES}/{other_id}"
    joined = datetime(2026, 11, 12, 12, tzinfo=UTC)
    async with sessions.begin() as session:
        await session.execute(
            league.update().where(league.c.id.in_([league_id, other_id])).values(created_at=joined)
        )
        await session.execute(
            league_member.update()
            .where(league_member.c.league_id.in_([league_id, other_id]))
            .values(joined_at=joined)
        )
        await session.execute(
            league_member.insert().values(
                league_id=league_id, user_id=admin, role="admin", joined_at=joined
            )
        )
        await session.execute(
            sa.update(Profile).where(Profile.user_id == owner).values(weight_kg=80)
        )
        gym_id = await session.scalar(
            exercise.insert()
            .values(user_id=owner, name="Gym", activity_type="gym")
            .returning(exercise.c.id)
        )

    async def submit(start, duration, *, retry=False):
        payload = {
            "client_session_id": str(uuid4()),
            "started_at": start.isoformat(),
            "ended_at": (start + duration).isoformat(),
            "exercises": [{"exercise_id": gym_id, "sets": [{"reps": 10, "weight_kg": "80"}]}],
        }
        response = await client.post("/api/v1/sessions", auth=alice, json=payload)
        assert response.status_code == 201, response.text
        source_id = response.json()["id"]
        if retry:
            response = await client.post("/api/v1/sessions", auth=alice, json=payload)
            assert response.status_code in (200, 201)
            assert response.json()["id"] == source_id
        return source_id

    async def page(suffix, *, at=path, auth=alice, **params):
        response = await client.get(at + "/" + suffix, auth=auth, params=params)
        assert response.status_code == 200, response.text
        return response.json()

    edit = {"name": "Configurable", "description": None, "scoring_rules": COUNT}
    for account, status in ((bob, 403), (eve, 404)):
        denied = await client.post(path + "/configuration", auth=account, files=parts(edit))
        assert denied.status_code == status
    invalid = await client.post(
        path + "/configuration", auth=alice, files=parts(edit | {"scoring_rules": None})
    )
    assert invalid.status_code == 422
    configured = await client.post(path + "/configuration", auth=alice, files=parts(edit))
    assert configured.status_code == 200, configured.text
    assert configured.json()["scoring_rules"] == COUNT
    first = await page("standings/rounds", auth=bob)
    assert first["rounds"][0]["scoring_rules"] == LEGACY
    first_id = first["current_round_id"]
    first_workout = await submit(now - timedelta(hours=2), timedelta(hours=1))
    assert (await page("standings/page", round_id=first_id))["items"][0]["score"] == "10"
    assert (await page("standings/page", at=other_path))["items"][0]["score"] == "60"
    async with sessions.begin() as session:
        await session.execute(
            sa.update(Profile).where(Profile.user_id == owner).values(weight_kg=None)
        )

    # These workouts start on Monday in LA despite straddling midnight UTC.
    # Post the latest-completing tie first, so ordering cannot depend on insertion.
    now = datetime(2026, 11, 17, 7, 45, tzinfo=UTC)
    await submit(datetime(2026, 11, 15, 15, 0, tzinfo=UTC), timedelta(minutes=45))
    late = await submit(datetime(2026, 11, 17, 6, 0, tzinfo=UTC), timedelta(minutes=15))
    early = await submit(datetime(2026, 11, 16, 23, 0, tzinfo=UTC), timedelta(minutes=10))
    earlier = await submit(
        datetime(2026, 11, 16, 19, 0, tzinfo=UTC),
        timedelta(minutes=15, seconds=59),
        retry=True,
    )
    short = await submit(datetime(2026, 11, 16, 18, 0, tzinfo=UTC), timedelta(minutes=9))
    current = await page("standings/rounds")
    current_id = current["current_round_id"]
    assert current_id != first_id
    assert [row["scoring_rules"] for row in current["rounds"]] == [COUNT, LEGACY]

    assert (await page("standings/page"))["items"][0]["score"] == "2"
    assert (await page("standings/page", scoring_formula="gym_volume"))["items"][0]["score"] == "10"
    assert (await page("standings/page", at=other_path))["items"][0]["score"] == "109"
    legacy = await page("standings/contributions", scoring_formula="gym_volume")
    assert [item["session_id"] for item in legacy["items"]] == [first_workout]
    mine = await page("standings/contributions", round_id=current_id, limit=1)
    next_page = await page(
        "standings/contributions", round_id=current_id, offset=mine["next_offset"]
    )
    assert [item["session_id"] for item in mine["items"] + next_page["items"]] == [early, earlier]
    assert mine["items"][0]["local_day"] == "2026-11-16"
    assert mine["items"][0]["calculation"] == {
        "session_id": early,
        "volume_kg_reps": None,
        "duration_us": "600000000",
        "body_weight_kg": None,
        "formula_version": "workout-count-v1",
    }
    peers = await page("standings/contributions", auth=bob)
    assert all("calculation" not in row for row in peers["items"])
    elapsed = await page(
        "standings/contributions", at=other_path, scoring_formula="training_minutes"
    )
    by_id = {item["session_id"]: item["score"] for item in elapsed["items"]}
    assert by_id == {late: "15", early: "10", earlier: "15", short: "9", first_workout: "60"}

    history = f"members/{owner}/score-history"
    first_page = await page(history, auth=bob, limit=1)
    second_page = await page(
        history,
        auth=bob,
        limit=1,
        before=first_page["next_before"],
        before_session_id=first_page["next_before_session_id"],
    )
    final_page = await page(
        history,
        auth=bob,
        before=second_page["next_before"],
        before_session_id=second_page["next_before_session_id"],
    )
    assert first_page["next_before"] == second_page["next_before"] == "2026-11-16"
    assert [row["session_id"] for row in first_page["items"] + second_page["items"]] == [
        earlier,
        early,
    ]
    assert [row["session_id"] for row in final_page["items"]] == [first_workout]
    assert final_page["next_before"] is final_page["next_before_session_id"] is None
    assert (await client.get(path + "/" + history, auth=eve)).status_code == 404
    assert (
        await client.get(
            path + "/standings/page",
            auth=alice,
            params={"round_id": current_id, "scoring_formula": "workout_count"},
        )
    ).status_code == 422

    async with sessions() as session:
        credited = await session.scalar(
            sa.select(sa.func.count())
            .select_from(league_score)
            .where(league_score.c.session_id == earlier)
        )
    assert credited == 2  # Each league counted the retried workout once.
    saved = await page("results/pending")
    now = datetime(2026, 11, 23, 8, tzinfo=UTC)
    rolled = await page("results/pending")
    assert rolled[0] == saved[0]
    assert rolled[1]["round_id"] == current_id
    assert rolled[1]["standings"][0]["score"] == "2"
