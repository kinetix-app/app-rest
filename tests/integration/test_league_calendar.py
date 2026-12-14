"""Calendar configuration, round history and access through the league API."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from app.features.leagues import pictures, results, standings_pages
from app.features.leagues.listing import list_leagues
from app.features.leagues.models import league, league_member, league_round
from tests.integration.test_league_configuration import parts
from tests.integration.test_league_listing import provision
from tests.integration.test_league_membership import league_api  # noqa: F401
from tests.integration.test_league_standings import seed_score

pytestmark = [pytest.mark.integration, pytest.mark.anyio]
LEAGUES = "/api/v1/leagues"


async def test_calendar_edits_apply_at_next_boundary_and_preserve_results(league_api, monkeypatch):  # noqa: F811
    client, sessions = league_api
    (alice, bob, eve), (owner, admin, _) = await provision(client)
    assert (
        await client.post(
            LEAGUES,
            json={"name": "Invalid", "timezone": "UTC", "round_frequency": "daily"},
            auth=alice,
        )
    ).status_code == 422
    created = await client.post(
        LEAGUES + "/configuration",
        auth=alice,
        files=parts(
            {"name": "Original", "timezone": "Europe/Madrid", "round_frequency": "biweekly"}
        ),
    )
    assert created.status_code == 201
    assert created.json()["round_frequency"] == "biweekly"
    league_id = created.json()["id"]
    path = f"{LEAGUES}/{league_id}"
    now = datetime(2026, 3, 26, 12, tzinfo=UTC)
    clock = SimpleNamespace(now=lambda tz: now)
    for module in (pictures, standings_pages, results):
        monkeypatch.setattr(module, "datetime", clock)
    created_at = datetime(2026, 3, 10, 15, tzinfo=UTC)
    async with sessions.begin() as session:
        await session.execute(
            league.update().where(league.c.id == league_id).values(created_at=created_at)
        )
        await session.execute(
            league_member.update()
            .where(league_member.c.league_id == league_id)
            .values(joined_at=created_at)
        )
        await session.execute(
            league_member.insert().values(
                league_id=league_id, user_id=admin, role="admin", joined_at=created_at
            )
        )
        await seed_score(session, league_id, owner, now - timedelta(hours=2), 80)

    pending_path = path + "/results/pending"
    closed_before = (await client.get(pending_path, auth=alice)).json()
    assert len(closed_before) == 1
    assert datetime.fromisoformat(closed_before[0]["start_at"]) == created_at
    assert datetime.fromisoformat(closed_before[0]["end_at"]) == datetime(
        2026, 3, 22, 23, tzinfo=UTC
    )
    configuration = path + "/configuration"
    for actor, expected in ((bob, 403), (eve, 404)):
        denied = await client.post(
            configuration,
            auth=actor,
            files=parts({"name": "Denied", "description": None, "round_frequency": "monthly"}),
        )
        assert denied.status_code == expected

    # The other admin can still update unrelated settings.
    accepted = await client.post(
        configuration, auth=bob, files=parts({"name": "Renamed", "description": None})
    )
    assert accepted.status_code == 200 and accepted.json()["round_frequency"] == "biweekly"
    invalid = await client.post(
        configuration,
        auth=alice,
        files=parts({"name": "Renamed", "description": None, "round_frequency": None}),
    )
    assert invalid.status_code == 422

    async def current(auth):
        response = await client.get(path + "/standings/rounds", auth=auth)
        assert response.status_code == 200, response.text
        data = response.json()
        return next(r for r in data["rounds"] if r["id"] == data["current_round_id"])

    original = await current(alice)
    assert original["start_at"] == "2026-03-22T23:00:00Z"
    assert original["end_at"] == "2026-04-05T22:00:00Z"
    changed = await client.post(
        configuration,
        auth=alice,
        files=parts({"name": "Renamed", "description": None, "round_frequency": "monthly"}),
    )
    assert changed.status_code == 200 and changed.json()["round_frequency"] == "monthly"
    assert (await client.get(path, auth=bob)).json()["round_frequency"] == "monthly"
    assert await current(bob) == original
    assert (await client.get(pending_path, auth=alice)).json() == closed_before
    async with sessions() as session:
        assert (await list_leagues(session, admin, now=now))[0].current_week_position == 2
        later = datetime(2026, 4, 5, 22, tzinfo=UTC)
        assert (await list_leagues(session, admin, now=later))[0].current_week_position == 1

    now = later
    replacement = await current(bob)
    assert replacement["round_frequency"] == "monthly"
    assert replacement["start_at"] == original["end_at"]
    assert replacement["end_at"] == "2026-04-30T22:00:00Z"
    next_results = (await client.get(pending_path, auth=alice)).json()
    assert next_results[0] == closed_before[0]
    assert next_results[1]["round_id"] == original["id"]


async def test_create_defaults_to_weekly_and_first_round_starts_at_creation(league_api):  # noqa: F811
    client, _ = league_api
    alice = httpx.BasicAuth("alice", "password")
    response = await client.post(LEAGUES, auth=alice, json={"name": "Default", "timezone": "UTC"})
    assert response.status_code == 201, response.text
    created = response.json()
    assert created["round_frequency"] == "weekly"
    path = f"{LEAGUES}/{created['id']}"
    configured = await client.post(
        path + "/configuration",
        auth=alice,
        files=parts({"name": "Default", "description": None, "round_frequency": "monthly"}),
    )
    assert configured.status_code == 200 and configured.json()["round_frequency"] == "monthly"
    response = await client.get(path + "/standings/rounds", auth=alice)
    assert response.status_code == 200, response.text
    [period] = response.json()["rounds"]
    assert period["round_frequency"] == "weekly"
    assert period["start_at"] == created["created_at"]
    assert datetime.fromisoformat(period["end_at"]).weekday() == 0


async def test_old_sparse_weekly_calendar_fills_gaps_without_replacing_saved_rounds(
    league_api,  # noqa: F811
    monkeypatch,
):
    client, sessions = league_api
    alice = httpx.BasicAuth("alice", "password")
    owner = (await client.get("/api/v1/me", auth=alice)).json()["id"]
    first = datetime(2026, 11, 2, tzinfo=UTC)
    latest = first + timedelta(days=14)
    async with sessions.begin() as session:
        league_id = await session.scalar(
            league.insert()
            .values(name="Weekly", timezone="UTC", created_by=owner, created_at=first)
            .returning(league.c.id)
        )
        await session.execute(
            league_member.insert().values(
                league_id=league_id, user_id=owner, role="admin", joined_at=first
            )
        )
        kept_ids = (
            await session.scalars(
                league_round.insert().returning(league_round.c.id, sort_by_parameter_order=True),
                [
                    {"league_id": league_id, "start_at": start, "end_at": start + timedelta(days=7)}
                    for start in (first, latest)
                ],
            )
        ).all()
    monkeypatch.setattr(standings_pages, "datetime", SimpleNamespace(now=lambda tz: latest))
    response = await client.get(f"{LEAGUES}/{league_id}/standings/rounds", auth=alice)
    assert response.status_code == 200, response.text
    earliest, filled, current = reversed(response.json()["rounds"])
    assert [earliest["id"], current["id"]] == kept_ids
    assert earliest["end_at"] == filled["start_at"]
    assert filled["end_at"] == current["start_at"]
    assert all(item["round_frequency"] == "weekly" for item in (earliest, filled, current))
