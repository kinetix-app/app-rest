"""Private penalty-pool edits take effect at the next round boundary."""

from datetime import datetime

import httpx
import pytest

from tests.integration.test_league_membership import league_api  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.anyio]


async def test_admin_schedules_pool_without_changing_active_or_previous_round(
    league_api,  # noqa: F811
    monkeypatch,
):
    from app.features.leagues import penalties

    client, _ = league_api
    owner, member, outsider = (
        httpx.BasicAuth(name, "password") for name in ("alice", "bob", "eve")
    )
    created = await client.post(
        "/api/v1/leagues", auth=owner, json={"name": "Penalty pool", "timezone": "UTC"}
    )
    league = f"/api/v1/leagues/{created.json()['id']}"
    url = f"{league}/penalty-pool"
    invitation = await client.post(f"{league}/invitations", auth=owner)
    token = invitation.json()["token"]
    assert (
        await client.post(f"/api/v1/league-invitations/{token}/accept", auth=member)
    ).status_code == 200

    body = {"penalties": [" Pick the next warm-up ", "Choose the next playlist"]}
    assert (await client.get(url, auth=outsider)).status_code == 404
    assert (await client.put(url, auth=outsider, json=body)).status_code == 404
    assert (await client.put(url, auth=member, json=body)).status_code == 403
    assert (
        await client.put(url, auth=owner, json={"penalties": ["Warm-up", "warm-UP"]})
    ).status_code == 422

    member_id = (await client.get("/api/v1/me", auth=member)).json()["id"]
    assert (
        await client.patch(f"{league}/members/{member_id}/role", auth=owner, json={"role": "admin"})
    ).status_code == 200
    scheduled = await client.put(url, auth=member, json=body)
    assert scheduled.status_code == 200
    state = scheduled.json()
    assert state["active_penalties"] == []
    assert state["configured_penalties"] == ["Pick the next warm-up", "Choose the next playlist"]
    assert (await client.get(url, auth=owner)).json() == state

    boundary = datetime.fromisoformat(state["takes_effect_at"])

    class BoundaryClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return boundary.astimezone(tz)

    monkeypatch.setattr(penalties, "datetime", BoundaryClock)
    applied = (await client.get(url, auth=member)).json()
    assert applied["active_penalties"] == state["configured_penalties"]
    assert applied["configured_penalties"] == applied["active_penalties"]
    assert applied["takes_effect_at"] is None

    removed = (await client.put(url, auth=owner, json={"penalties": []})).json()
    assert removed["configured_penalties"] == []
    assert removed["active_penalties"] == applied["active_penalties"]
    assert datetime.fromisoformat(removed["takes_effect_at"]) > boundary
