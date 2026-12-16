"""Round closure saves one shared, replayable choice from its original pool."""

import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from tests.integration.test_league_membership import league_api  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.anyio]


async def test_spin_reveals_same_round_choice_after_retry_edits_and_acknowledgement(league_api):  # noqa: F811
    from app.features.leagues.calendar import weekly_bounds
    from app.features.leagues.models import league, league_member, league_penalty_pool

    client, sessions = league_api
    alice, bob, outsider = (httpx.BasicAuth(name, "password") for name in ("alice", "bob", "eve"))
    a, b = [(await client.get("/api/v1/me", auth=auth)).json()["id"] for auth in (alice, bob)]
    created = await client.post(
        "/api/v1/leagues", auth=alice, json={"name": "Roulette", "timezone": "UTC"}
    )
    lid = created.json()["id"]
    path = f"/api/v1/leagues/{lid}"
    current, _ = weekly_bounds(datetime.now(UTC), "UTC")
    first = current - timedelta(days=14)
    second = current - timedelta(days=7)
    original = ["Pick a warm-up", "Choose a playlist"]
    async with sessions.begin() as session:
        await session.execute(league.update().where(league.c.id == lid).values(created_at=first))
        await session.execute(
            league_member.update().where(league_member.c.league_id == lid).values(joined_at=first)
        )
        await session.execute(
            league_member.insert().values(league_id=lid, user_id=b, joined_at=second, role="member")
        )
        await session.execute(
            league_penalty_pool.insert(),
            [
                {"league_id": lid, "effective_at": first, "penalties": original},
                {"league_id": lid, "effective_at": current, "penalties": ["New pool"]},
            ],
        )

    pending = f"{path}/results/pending"
    a_response, b_response = await asyncio.gather(
        client.get(pending, auth=alice), client.get(pending, auth=bob)
    )
    assert a_response.status_code == b_response.status_code == 200
    solo, shared = a_response.json()
    assert b_response.json() == [shared]
    assert solo["penalty_options"] == []
    assert set(shared["loser_user_ids"]) == {a, b}
    assert shared["penalty_options"] == original
    assert "selected_penalty_index" not in shared

    spin = f"{path}/results/{shared['id']}/spin"
    assert (await client.post(spin, auth=outsider)).status_code == 404
    assert (await client.post(f"{path}/results/{solo['id']}/spin", auth=alice)).status_code == 404
    revealed = await client.post(spin, auth=alice)
    assert revealed.status_code == 200
    draw = revealed.json()
    assert draw["penalty"] == original[draw["selected_index"]]
    assert (await client.post(spin, auth=bob)).json() == draw

    detail = f"/api/v1/leagues/results/by-id/{shared['id']}?penalty=true"
    assert (await client.get(detail, auth=outsider)).status_code == 404
    for auth in (alice, bob):
        assert (await client.get(detail, auth=auth)).json()["penalty"] == draw["penalty"]
        inbox = (await client.get("/api/v1/me/notifications", auth=auth)).json()
        assert [item["target_id"] for item in inbox if item["kind"] == "league_penalty"] == [
            shared["id"]
        ]

    assert (
        await client.put(f"{path}/penalty-pool", auth=alice, json={"penalties": []})
    ).status_code == 200
    assert (
        await client.post(f"{path}/results/{shared['id']}/acknowledge", auth=alice)
    ).status_code == 204
    assert (await client.get(pending, auth=alice)).json() == []
    assert (await client.post(spin, auth=alice)).json() == draw
