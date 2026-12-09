"""League departure preserves competition history and deletion removes league data."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest
import sqlalchemy as sa

from app.features.leagues.calendar import weekly_bounds
from app.features.leagues.models import (
    league,
    league_invitation,
    league_member,
    league_membership_absence,
    league_penalty_pool,
    league_round,
    league_score,
)
from app.features.leagues.result_models import league_result
from app.features.leagues.results import pending_results
from app.features.training.models import training_session
from tests.integration.test_league_membership import league_api  # noqa: F401
from tests.integration.test_league_standings import seed_score

pytestmark = [pytest.mark.integration, pytest.mark.anyio]


async def join(client, url, owner, member):
    invitation = await client.post(f"{url}/invitations", auth=owner)
    invite_url = f"/api/v1/league-invitations/{invitation.json()['token']}"
    assert (await client.post(f"{invite_url}/accept", auth=member)).status_code == 200
    return invite_url


async def test_departure_excludes_losers_without_erasing_current_or_past_scores(
    league_api,  # noqa: F811
):
    client, sessions = league_api
    alice, bob, eve = (httpx.BasicAuth(name, "password") for name in ("alice", "bob", "eve"))
    a, b, e = [
        (await client.get("/api/v1/me", auth=auth)).json()["id"] for auth in (alice, bob, eve)
    ]
    created = await client.post(
        "/api/v1/leagues",
        auth=alice,
        json={"name": "Departure", "timezone": "UTC", "penalties": ["Choose a warm-up"]},
    )
    lid = created.json()["id"]
    url = f"/api/v1/leagues/{lid}"
    await join(client, url, alice, bob)
    await join(client, url, alice, eve)
    now = datetime.now(UTC)
    start, boundary = weekly_bounds(now, "UTC")
    previous = start - timedelta(days=7)
    async with sessions.begin() as session:
        await session.execute(league.update().where(league.c.id == lid).values(created_at=previous))
        await session.execute(
            league_member.update()
            .where(league_member.c.league_id == lid)
            .values(joined_at=previous)
        )
        await seed_score(session, lid, b, previous + timedelta(hours=1), 1)
        await seed_score(session, lid, b, start, 1)
        for member in (a, e):
            await seed_score(session, lid, member, previous + timedelta(hours=1), 5)
            await seed_score(session, lid, member, start, 5)

    assert (await client.delete(f"{url}/members/me", auth=bob)).status_code == 204
    assert (await client.delete(f"{url}/members/me", auth=bob)).status_code == 204
    assert (await client.get("/api/v1/leagues", auth=bob)).json() == []
    assert (await client.get(url, auth=bob)).status_code == 404
    assert (await client.get(f"{url}/standings/rounds", auth=bob)).status_code == 404
    assert (await client.get(f"{url}/picture", auth=bob)).status_code == 404
    assert {m["user_id"] for m in (await client.get(url, auth=alice)).json()["members"]} == {a, e}
    history = await client.get(f"{url}/members/{b}/score-history", auth=alice)
    assert [item["score"] for item in history.json()["items"]] == ["1", "1"]

    async with sessions() as session:
        previous_result, departure_round, next_round = await pending_results(
            session, a, lid, now=boundary + timedelta(days=7, seconds=1)
        )
    assert previous_result["loser_user_ids"] == [b]
    assert set(departure_round["loser_user_ids"]) == {a, e}
    assert [item["score"] for item in departure_round["standings"] if item["user_id"] == b] == ["1"]
    assert {item["user_id"] for item in next_round["standings"]} == {a, e}


async def test_admin_delete_is_permanent_and_preserves_source_workouts(league_api):  # noqa: F811
    client, sessions = league_api
    alice, bob, eve = (httpx.BasicAuth(name, "password") for name in ("alice", "bob", "eve"))
    a, b = [(await client.get("/api/v1/me", auth=auth)).json()["id"] for auth in (alice, bob)]
    created = await client.post(
        "/api/v1/leagues",
        auth=alice,
        json={"name": "Deletion", "timezone": "UTC", "penalties": ["Choose a warm-up"]},
    )
    lid = created.json()["id"]
    url = f"/api/v1/leagues/{lid}"
    invite_url = await join(client, url, alice, bob)
    assert (await client.delete(url, auth=bob)).status_code == 403
    assert (await client.delete(url, auth=eve)).status_code == 404
    assert (await client.delete(f"{url}/members/me", auth=alice)).status_code == 409
    assert (await client.delete(f"{url}/members/me", auth=bob)).status_code == 204
    assert not (await client.get(invite_url, auth=bob)).json()["already_member"]
    assert (await client.post(f"{invite_url}/accept", auth=bob)).status_code == 200
    assert (
        await client.patch(f"{url}/members/{b}/role", auth=alice, json={"role": "admin"})
    ).status_code == 200
    start, _ = weekly_bounds(datetime.now(UTC), "UTC")
    previous = start - timedelta(days=7)
    async with sessions.begin() as session:
        await session.execute(league.update().where(league.c.id == lid).values(created_at=previous))
        await session.execute(
            league_member.update()
            .where(league_member.c.league_id == lid)
            .values(joined_at=previous)
        )
        await seed_score(session, lid, a, previous + timedelta(hours=1), 5)
        workout = await session.scalar(
            sa.select(league_score.c.session_id).where(league_score.c.league_id == lid)
        )
    results = (await client.get(f"{url}/results/pending", auth=alice)).json()
    assert (
        await client.post(f"{url}/results/{results[0]['id']}/acknowledge", auth=alice)
    ).status_code == 204

    assert (await client.delete(url, auth=bob)).status_code == 204
    assert (await client.get(url, auth=alice)).status_code == 404
    assert (await client.get(invite_url, auth=bob)).status_code == 404
    assert (await client.delete(url, auth=bob)).status_code == 404
    async with sessions() as session:
        for table in (
            league_invitation,
            league_penalty_pool,
            league_membership_absence,
            league_score,
            league_result,
            league_round,
            league_member,
        ):
            assert not await session.scalar(sa.select(sa.exists().where(table.c.league_id == lid)))
        assert (
            await session.scalar(
                sa.select(training_session.c.id).where(training_session.c.id == workout)
            )
            == workout
        )
