"""League result and penalty post sharing, LEAGUE visibility, and snapshot immutability."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest
import sqlalchemy as sa

from app.features.leagues.calendar import weekly_bounds
from app.features.leagues.models import league, league_member, league_penalty_pool, league_score
from app.features.leagues.result_models import league_result
from app.features.posts.models import post
from app.features.training.models import training_session
from tests.integration.test_league_standings import seed_score
from tests.integration.test_posts import POSTS, png, posts_api  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.anyio]


async def _setup_closed_round(
    client: httpx.AsyncClient,
    sessions,
    alice: httpx.BasicAuth,
    bob: httpx.BasicAuth,
    alice_id: int,
    bob_id: int,
    *,
    penalties: list[str] | None = None,
    scoring_formula: str = "workout_count",
):
    created = await client.post(
        "/api/v1/leagues",
        auth=alice,
        json={"name": "Iron Squad", "timezone": "UTC"},
    )
    assert created.status_code == 201, created.text
    lid = created.json()["id"]
    current, _ = weekly_bounds(datetime.now(UTC), "UTC")
    prior_start = current - timedelta(days=7)
    async with sessions.begin() as session:
        await session.execute(
            league.update()
            .where(league.c.id == lid)
            .values(created_at=prior_start, scoring_formula=scoring_formula)
        )
        await session.execute(
            league_member.update()
            .where(league_member.c.league_id == lid)
            .values(joined_at=prior_start)
        )
        await session.execute(
            league_member.insert().values(
                league_id=lid, user_id=bob_id, role="member", joined_at=prior_start
            )
        )
        if penalties:
            await session.execute(
                league_penalty_pool.insert().values(
                    league_id=lid, effective_at=prior_start, penalties=penalties
                )
            )
        await seed_score(session, lid, alice_id, prior_start + timedelta(days=1), 3)
        await seed_score(session, lid, bob_id, prior_start + timedelta(days=2), 1)
    pending = await client.get(f"/api/v1/leagues/{lid}/results/pending", auth=alice)
    assert pending.status_code == 200, pending.text
    results = pending.json()
    assert len(results) == 1
    return lid, results[0]


async def test_league_result_and_penalty_sharing_visibility_and_immutability(posts_api):  # noqa: F811
    api = posts_api
    penalties = ["Bring protein shakes", "50 burpees"]
    lid, saved = await _setup_closed_round(
        api.client,
        api.sessions,
        api.alice,
        api.bob,
        api.alice_id,
        api.bob_id,
        penalties=penalties,
    )
    result_id = saved["id"]

    # Closing a round never creates a feed post automatically.
    async with api.sessions() as session:
        assert await session.scalar(sa.select(sa.func.count()).select_from(post)) == 0
        snapshot_before = await session.scalar(
            sa.select(league_result.c.snapshot).where(league_result.c.id == result_id)
        )
        scores_before = (
            await session.execute(
                sa.select(league_score.c.user_id, league_score.c.score)
                .where(league_score.c.league_id == lid)
                .order_by(league_score.c.user_id)
            )
        ).all()
        session_count_before = await session.scalar(
            sa.select(sa.func.count()).select_from(training_session)
        )

    # Reveal penalty via spin; saved results endpoint hides penalty until acknowledged.
    before_ack = await api.client.get(f"/api/v1/leagues/{lid}/results", auth=api.bob)
    assert before_ack.status_code == 200
    assert before_ack.json()[0]["result_id"] == result_id
    assert before_ack.json()[0]["has_penalty"] is True
    assert before_ack.json()[0]["selected_penalty"] is None
    assert before_ack.json()[0]["already_shared"] is False

    spun = await api.client.post(f"/api/v1/leagues/{lid}/results/{result_id}/spin", auth=api.bob)
    assert spun.status_code == 200
    expected_penalty = spun.json()["penalty"]
    assert (
        await api.client.post(
            f"/api/v1/leagues/{lid}/results/{result_id}/acknowledge", auth=api.bob
        )
    ).status_code == 204

    after_ack = await api.client.get(f"/api/v1/leagues/{lid}/results", auth=api.bob)
    assert after_ack.status_code == 200
    assert after_ack.json()[0]["selected_penalty"] == expected_penalty
    assert after_ack.json()[0]["author_is_loser"] is True

    # Composer options expose the eligible unshared result for both Alice and Bob.
    bob_options = (
        await api.client.get(
            f"{POSTS}/league-result-options",
            params={"selected_result_id": result_id},
            auth=api.bob,
        )
    ).json()
    assert bob_options["selected"]["result_id"] == result_id
    assert bob_options["selected"]["scoring_rules"]["formula"] == "workout_count"
    assert bob_options["selected"]["author_score"] == "1"
    assert bob_options["selected"]["author_position"] == 2
    assert bob_options["selected"]["author_is_loser"] is True
    assert bob_options["selected"]["selected_penalty"] == expected_penalty
    assert bob_options["selected_already_shared"] is False

    # Outsider Carol cannot see the option or publish the result.
    carol_options = (
        await api.client.get(
            f"{POSTS}/league-result-options",
            params={"selected_result_id": result_id},
            auth=api.carol,
        )
    ).json()
    assert carol_options == {"items": [], "selected": None, "selected_already_shared": False}
    assert (
        await api.client.post(
            POSTS,
            auth=api.carol,
            data={"league_result_id": str(result_id), "visibility": "PUBLIC"},
        )
    ).status_code == 422

    # Alice (winner) shares the result to the whole league (LEAGUE visibility) with a photo.
    alice_res = await api.client.post(
        POSTS,
        auth=api.alice,
        data={
            "league_result_id": str(result_id),
            "visibility": "LEAGUE",
            "caption": "Top of the table!",
            "description": "Great week team",
        },
        files=[("files", ("win.png", png(), "image/png"))],
    )
    assert alice_res.status_code == 201, alice_res.text
    alice_post = alice_res.json()
    assert alice_post["visibility"] == "LEAGUE"
    assert alice_post["type"] == "LEAGUE_RESULT"
    assert alice_post["league_id"] == lid
    assert alice_post["league_name"] == "Iron Squad"
    assert alice_post["league_result"]["author_score"] == "3"
    assert alice_post["league_result"]["author_position"] == 1
    assert alice_post["league_result"]["author_is_loser"] is False
    assert alice_post["league_result"]["scoring_rules"]["formula"] == "workout_count"
    assert alice_post["league_result"]["selected_penalty"] == expected_penalty

    # Alice cannot share the same saved round result a second time.
    dup = await api.client.post(
        POSTS,
        auth=api.alice,
        data={"league_result_id": str(result_id), "visibility": "PUBLIC"},
    )
    assert dup.status_code == 409
    alice_options_after = (
        await api.client.get(
            f"{POSTS}/league-result-options",
            params={"selected_result_id": result_id},
            auth=api.alice,
        )
    ).json()
    assert alice_options_after["selected"] is None
    assert alice_options_after["selected_already_shared"] is True

    # Bob (loser) can also share the same round once, as a PUBLIC penalty post.
    bob_res = await api.client.post(
        POSTS,
        auth=api.bob,
        data={
            "league_result_id": str(result_id),
            "visibility": "PUBLIC",
            "caption": "Penalty accepted",
        },
    )
    assert bob_res.status_code == 201, bob_res.text
    bob_post = bob_res.json()
    assert bob_post["visibility"] == "PUBLIC"
    assert bob_post["type"] == "LEAGUE_PENALTY"
    assert bob_post["league_result"]["author_score"] == "1"
    assert bob_post["league_result"]["author_position"] == 2
    assert bob_post["league_result"]["author_is_loser"] is True
    assert bob_post["league_result"]["selected_penalty"] == expected_penalty

    # Active member Bob (not Alice's friend) sees Alice's LEAGUE post in feed, direct GET,
    # likes, comments, and media.
    bob_friends_feed = (await api.client.get(f"{POSTS}?scope=friends", auth=api.bob)).json()
    assert [item["id"] for item in bob_friends_feed["items"]] == [bob_post["id"], alice_post["id"]]
    assert (await api.client.get(f"{POSTS}/{alice_post['id']}", auth=api.bob)).status_code == 200
    assert (
        await api.client.put(f"{POSTS}/{alice_post['id']}/like", auth=api.bob)
    ).status_code == 200
    assert (
        await api.client.post(
            f"{POSTS}/{alice_post['id']}/comments", auth=api.bob, json={"comment": "Next week!"}
        )
    ).status_code == 201
    media_url = alice_post["media"][0]["url"]
    assert (await api.client.get(media_url, auth=api.bob)).status_code == 200

    # Outsider Carol cannot see Alice's LEAGUE post anywhere, but CAN see Bob's PUBLIC post.
    carol_everyone = (await api.client.get(f"{POSTS}?scope=everyone", auth=api.carol)).json()
    assert [item["id"] for item in carol_everyone["items"]] == [bob_post["id"]]
    assert (await api.client.get(f"{POSTS}/{alice_post['id']}", auth=api.carol)).status_code == 404
    assert (
        await api.client.put(f"{POSTS}/{alice_post['id']}/like", auth=api.carol)
    ).status_code == 404
    assert (
        await api.client.get(f"{POSTS}/{alice_post['id']}/comments", auth=api.carol)
    ).status_code == 404
    assert (await api.client.get(media_url, auth=api.carol)).status_code == 404

    # When Bob leaves the league, Bob immediately loses access to Alice's LEAGUE post,
    # while keeping access to his own post.
    assert (
        await api.client.delete(f"/api/v1/leagues/{lid}/members/me", auth=api.bob)
    ).status_code == 204
    assert (await api.client.get(f"{POSTS}/{alice_post['id']}", auth=api.bob)).status_code == 404
    assert (
        await api.client.put(f"{POSTS}/{alice_post['id']}/like", auth=api.bob)
    ).status_code == 404
    assert (
        await api.client.get(f"{POSTS}/{alice_post['id']}/comments", auth=api.bob)
    ).status_code == 404
    assert (await api.client.get(media_url, auth=api.bob)).status_code == 404
    bob_feed_after_leave = (await api.client.get(f"{POSTS}?scope=everyone", auth=api.bob)).json()
    assert [item["id"] for item in bob_feed_after_leave["items"]] == [bob_post["id"]]

    # Author Alice still sees her own LEAGUE post, and snapshot/scores/sessions are untouched.
    assert (await api.client.get(f"{POSTS}/{alice_post['id']}", auth=api.alice)).status_code == 200
    async with api.sessions() as session:
        assert (
            await session.scalar(
                sa.select(league_result.c.snapshot).where(league_result.c.id == result_id)
            )
            == snapshot_before
        )
        assert (
            await session.execute(
                sa.select(league_score.c.user_id, league_score.c.score)
                .where(league_score.c.league_id == lid)
                .order_by(league_score.c.user_id)
            )
        ).all() == scores_before
        assert (
            await session.scalar(sa.select(sa.func.count()).select_from(training_session))
            == session_count_before
        )

    # Deleting the league clears FK references cleanly without failing.
    assert (await api.client.delete(f"/api/v1/leagues/{lid}", auth=api.alice)).status_code == 204
    assert (await api.client.get(f"{POSTS}/{bob_post['id']}", auth=api.carol)).status_code == 200


async def test_league_post_validation_edge_cases(posts_api):  # noqa: F811
    api = posts_api
    lid, saved = await _setup_closed_round(
        api.client,
        api.sessions,
        api.alice,
        api.bob,
        api.alice_id,
        api.bob_id,
        penalties=None,
    )
    result_id = saved["id"]

    # LEAGUE visibility without a league_id or league_result_id fails with 422.
    assert (
        await api.client.post(POSTS, auth=api.alice, data={"caption": "Hi", "visibility": "LEAGUE"})
    ).status_code == 422

    # Non-member cannot post with LEAGUE visibility to another league.
    assert (
        await api.client.post(
            POSTS,
            auth=api.carol,
            data={"caption": "Hi", "visibility": "LEAGUE", "league_id": str(lid)},
        )
    ).status_code == 422

    # Requesting LEAGUE_PENALTY on a round without a penalty fails with 422.
    assert (
        await api.client.post(
            POSTS,
            auth=api.alice,
            data={
                "league_result_id": str(result_id),
                "post_type": "LEAGUE_PENALTY",
                "visibility": "LEAGUE",
            },
        )
    ).status_code == 422

    # Mismatched league_id with league_result_id fails with 422.
    other = (
        await api.client.post(
            "/api/v1/leagues", auth=api.alice, json={"name": "Other", "timezone": "UTC"}
        )
    ).json()["id"]
    assert (
        await api.client.post(
            POSTS,
            auth=api.alice,
            data={
                "league_id": str(other),
                "league_result_id": str(result_id),
                "visibility": "LEAGUE",
            },
        )
    ).status_code == 422

    # PRIVATE and FRIENDS league result posts enforce their respective audiences.
    priv = await api.client.post(
        POSTS,
        auth=api.alice,
        data={"league_result_id": str(result_id), "visibility": "PRIVATE"},
    )
    assert priv.status_code == 201
    priv_id = priv.json()["id"]
    assert (await api.client.get(f"{POSTS}/{priv_id}", auth=api.alice)).status_code == 200
    assert (await api.client.get(f"{POSTS}/{priv_id}", auth=api.bob)).status_code == 404

    # Deleting Alice's post allows sharing the result again.
    assert (await api.client.delete(f"{POSTS}/{priv_id}", auth=api.alice)).status_code == 204
    re_shared = await api.client.post(
        POSTS,
        auth=api.alice,
        data={"league_result_id": str(result_id), "visibility": "FRIENDS"},
    )
    assert re_shared.status_code == 201
    assert (
        await api.client.get(f"{POSTS}/{re_shared.json()['id']}", auth=api.bob)
    ).status_code == 404
