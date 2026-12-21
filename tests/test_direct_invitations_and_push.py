"""Unit tests for direct invitations routers, friend push delivery, and round-closure helpers."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import HTTPException

from app import main as app_main
from app.features.jams import direct_invitations_router as jam_router
from app.features.jams.direct_invitations import (
    JamAlreadyParticipant,
    JamDirectInvitationClosed,
    JamDirectInvitationCreate,
    JamDirectInvitationNotFound,
)
from app.features.jams.errors import (
    JamActionForbidden,
    JamClosed,
    JamNotFound,
    JamNotFriends,
)
from app.features.leagues import direct_invitations_router as league_router
from app.features.leagues import results as league_results
from app.features.leagues import results_router as league_results_router
from app.features.leagues.direct_invitations import (
    DirectInvitationAlreadyMember,
    DirectInvitationClosed,
    DirectInvitationCreate,
    DirectInvitationNotFound,
    DirectInvitationNotFriends,
)
from app.features.leagues.errors import LeagueForbidden, LeagueNotFound
from app.features.notifications.friend_push import (
    _build_push_body,
    deliver_friend_events,
    deliver_queued_push_events,
)


def _request_with_state():
    state = SimpleNamespace(
        session_factory=Mock(),
        push_sender=Mock(),
        jam_hub=SimpleNamespace(publish=Mock()),
    )
    return SimpleNamespace(app=SimpleNamespace(state=state))


def test_build_push_body_formats_all_notification_kinds():
    assert (
        _build_push_body("league_round_result", None, "Alpha") == "Round results are ready: Alpha"
    )
    assert _build_push_body("league", None, "") == "Round results are ready"
    assert _build_push_body("league_penalty", None, "Alpha") == "You received a penalty: Alpha"
    assert _build_push_body("league_penalty", None, "") == "You received a penalty"
    assert _build_push_body("jam_invitation", "Alice", "Leg day") == (
        "Alice invited you to a Jam: Leg day"
    )
    assert _build_push_body("jam_ended", "Alice", "") == "Alice ended the Jam for everyone"
    assert _build_push_body("league_invitation", None, "Beta") == (
        "Someone invited you to a league: Beta"
    )
    assert _build_push_body("league_accepted", "Bob", "Beta") == (
        "Bob accepted your league invitation: Beta"
    )


@pytest.mark.anyio
async def test_deliver_queued_push_events_resolves_actor_and_handles_failures():
    lookup_session = AsyncMock()
    lookup_session.scalar.return_value = "Alice"
    session_ctx = AsyncMock()
    session_ctx.__aenter__.return_value = lookup_session
    session_ctx.__aexit__.return_value = None
    session_factory = Mock(return_value=session_ctx)
    push_sender = Mock()

    with patch(
        "app.features.notifications.friend_push.send_notification_to_user",
        new_callable=AsyncMock,
    ) as send_mock:
        send_mock.side_effect = [None, RuntimeError("boom")]
        await deliver_queued_push_events(
            [
                (2, 1, "jam_invitation", 10, "Leg day"),
                (3, None, "league_round_result", 20, "Weekly"),
            ],
            session_factory,
            push_sender,
        )
        assert send_mock.await_count == 2
        first_message = send_mock.await_args_list[0].args[3]
        second_message = send_mock.await_args_list[1].args[3]
        assert first_message.body == "Alice invited you to a Jam: Leg day"
        assert first_message.data["actor_id"] == "1"
        assert second_message.body == "Round results are ready: Weekly"
        assert second_message.data["actor_id"] == "0"


@pytest.mark.anyio
async def test_deliver_friend_events_pops_session_info():
    session = SimpleNamespace(info={})
    request = _request_with_state()
    await deliver_friend_events(session, request)

    session.info["friend_push_events"] = [(2, None, "league_penalty", 5, "Cup")]
    with patch(
        "app.features.notifications.friend_push.deliver_queued_push_events",
        new_callable=AsyncMock,
    ) as deliver_mock:
        await deliver_friend_events(session, request)
    deliver_mock.assert_awaited_once()
    assert session.info == {}


@pytest.mark.anyio
async def test_league_direct_router_success_and_errors():
    user = SimpleNamespace(id=1)
    session = AsyncMock()
    request = _request_with_state()

    with patch(
        "app.features.leagues.direct_invitations_router.direct_invitations.list_invitable_friends",
        new_callable=AsyncMock,
        return_value=[],
    ):
        assert await league_router.get_invitable_friends(10, user, session) == []

    for exc, code in ((LeagueNotFound(), 404), (LeagueForbidden(), 403)):
        with (
            patch(
                "app.features.leagues.direct_invitations_router.direct_invitations.list_invitable_friends",
                new_callable=AsyncMock,
                side_effect=exc,
            ),
            pytest.raises(HTTPException) as err,
        ):
            await league_router.get_invitable_friends(10, user, session)
        assert err.value.status_code == code

    with (
        patch(
            "app.features.leagues.direct_invitations_router.direct_invitations.send_direct_invitation",
            new_callable=AsyncMock,
            return_value=SimpleNamespace(id=1),
        ),
        patch(
            "app.features.leagues.direct_invitations_router.deliver_friend_events",
            new_callable=AsyncMock,
        ) as deliver_mock,
    ):
        res = await league_router.post_direct_invitation(
            10, DirectInvitationCreate(user_id=2), request, user, session
        )
        assert res.id == 1
        deliver_mock.assert_awaited_once()

    for exc, code in (
        (LeagueNotFound(), 404),
        (LeagueForbidden(), 403),
        (DirectInvitationNotFriends(), 403),
        (DirectInvitationAlreadyMember(), 409),
    ):
        with (
            patch(
                "app.features.leagues.direct_invitations_router.direct_invitations.send_direct_invitation",
                new_callable=AsyncMock,
                side_effect=exc,
            ),
            pytest.raises(HTTPException) as err,
        ):
            await league_router.post_direct_invitation(
                10, DirectInvitationCreate(user_id=2), request, user, session
            )
        assert err.value.status_code == code

    with patch(
        "app.features.leagues.direct_invitations_router.direct_invitations.list_incoming_invitations",
        new_callable=AsyncMock,
        return_value=[],
    ):
        assert await league_router.list_my_league_invitations(user, session) == []

    with (
        patch(
            "app.features.leagues.direct_invitations_router.direct_invitations.get_incoming_invitation",
            new_callable=AsyncMock,
            side_effect=DirectInvitationNotFound(),
        ),
        pytest.raises(HTTPException) as err,
    ):
        await league_router.get_my_league_invitation(5, user, session)
    assert err.value.status_code == 404

    with (
        patch(
            "app.features.leagues.direct_invitations_router.direct_invitations.accept_direct_invitation",
            new_callable=AsyncMock,
            side_effect=DirectInvitationClosed(),
        ),
        pytest.raises(HTTPException) as err,
    ):
        await league_router.accept_my_league_invitation(5, user, session, request)
    assert err.value.status_code == 409

    with patch(
        "app.features.leagues.direct_invitations_router.direct_invitations.decline_direct_invitation",
        new_callable=AsyncMock,
    ):
        resp = await league_router.decline_my_league_invitation(5, user, session)
        assert resp.status_code == 204


@pytest.mark.anyio
async def test_jam_direct_router_success_and_errors():
    user = SimpleNamespace(id=1)
    session = AsyncMock()
    request = _request_with_state()

    for exc, code in ((JamNotFound(), 404), (JamActionForbidden(), 403), (JamClosed(), 410)):
        with (
            patch(
                "app.features.jams.direct_invitations_router.direct_invitations.list_invitable_friends",
                new_callable=AsyncMock,
                side_effect=exc,
            ),
            pytest.raises(HTTPException) as err,
        ):
            await jam_router.get_invitable_friends(10, user, session)
        assert err.value.status_code == code

    with (
        patch(
            "app.features.jams.direct_invitations_router.direct_invitations.send_direct_invitation",
            new_callable=AsyncMock,
            return_value=SimpleNamespace(id=1),
        ),
        patch(
            "app.features.jams.direct_invitations_router.deliver_friend_events",
            new_callable=AsyncMock,
        ) as deliver_mock,
    ):
        res = await jam_router.post_direct_invitation(
            10, JamDirectInvitationCreate(user_id=2), request, user, session
        )
        assert res.id == 1
        deliver_mock.assert_awaited_once()

    for exc, code in (
        (JamNotFound(), 404),
        (JamActionForbidden(), 403),
        (JamClosed(), 410),
        (JamNotFriends(), 403),
        (JamAlreadyParticipant(), 409),
    ):
        with (
            patch(
                "app.features.jams.direct_invitations_router.direct_invitations.send_direct_invitation",
                new_callable=AsyncMock,
                side_effect=exc,
            ),
            pytest.raises(HTTPException) as err,
        ):
            await jam_router.post_direct_invitation(
                10, JamDirectInvitationCreate(user_id=2), request, user, session
            )
        assert err.value.status_code == code

    with (
        patch(
            "app.features.jams.direct_invitations_router.direct_invitations.accept_direct_invitation",
            new_callable=AsyncMock,
            return_value=SimpleNamespace(id=99),
        ),
        patch("app.features.jams.direct_invitations_router.publish") as publish_mock,
    ):
        detail = await jam_router.accept_my_jam_invitation(5, request, user, session)
        assert detail.id == 99
        publish_mock.assert_called_once()

    for exc, code in (
        (JamDirectInvitationNotFound(), 404),
        (JamDirectInvitationClosed(), 409),
        (JamClosed(), 410),
        (JamNotFriends(), 403),
    ):
        with (
            patch(
                "app.features.jams.direct_invitations_router.direct_invitations.accept_direct_invitation",
                new_callable=AsyncMock,
                side_effect=exc,
            ),
            pytest.raises(HTTPException) as err,
        ):
            await jam_router.accept_my_jam_invitation(5, request, user, session)
        assert err.value.status_code == code

    with patch(
        "app.features.jams.direct_invitations_router.direct_invitations.decline_direct_invitation",
        new_callable=AsyncMock,
    ):
        resp = await jam_router.decline_my_jam_invitation(5, user, session)
        assert resp.status_code == 204


@pytest.mark.anyio
async def test_result_detail_and_close_due_rounds_once():
    user = SimpleNamespace(id=1)
    session = AsyncMock()
    with patch(
        "app.features.leagues.results_router.read_saved_result",
        new_callable=AsyncMock,
        return_value={"result_id": 7},
    ):
        assert await league_results_router.result_detail(7, user, session, penalty=True) == {
            "result_id": 7
        }

    with (
        patch(
            "app.features.leagues.results_router.read_saved_result",
            new_callable=AsyncMock,
            side_effect=LeagueNotFound(),
        ),
        pytest.raises(HTTPException) as err,
    ):
        await league_results_router.result_detail(7, user, session)
    assert err.value.status_code == 404

    read_session = AsyncMock()
    read_session.scalars.return_value = Mock(all=Mock(return_value=[11]))
    write_session = AsyncMock()
    write_session.execute.return_value = Mock(
        mappings=Mock(return_value=Mock(one_or_none=Mock(return_value=SimpleNamespace(id=11))))
    )
    write_session.info = {"friend_push_events": [(1, None, "league_round_result", 7, "Weekly")]}

    read_ctx = AsyncMock()
    read_ctx.__aenter__.return_value = read_session
    read_ctx.__aexit__.return_value = None
    write_ctx = AsyncMock()
    write_ctx.__aenter__.return_value = write_session
    write_ctx.__aexit__.return_value = None
    session_factory = Mock(side_effect=[read_ctx, write_ctx])
    push_sender = Mock()

    with (
        patch("app.features.leagues.results.close_rounds", new_callable=AsyncMock) as close_mock,
        patch(
            "app.features.leagues.results.deliver_queued_push_events",
            new_callable=AsyncMock,
        ) as deliver_mock,
    ):
        await league_results.close_due_rounds_once(session_factory, push_sender)
        close_mock.assert_awaited_once()
        deliver_mock.assert_awaited_once()


@pytest.mark.anyio
async def test_league_direct_invitations_service_flows():
    from datetime import UTC, datetime

    from app.features.leagues import direct_invitations as league_di

    session = AsyncMock()
    session.execute.return_value = Mock(
        mappings=Mock(
            return_value=[
                {
                    "id": 2,
                    "display_name": "Bob",
                    "picture_blob_name": "pic.png",
                    "pending_invitation": False,
                }
            ]
        )
    )
    with patch(
        "app.features.leagues.direct_invitations.service.require_league_admin",
        new_callable=AsyncMock,
    ):
        friends = await league_di.list_invitable_friends(session, 1, 10)
    assert len(friends) == 1
    assert friends[0].user.has_picture is True

    # send_direct_invitation: not friends / already member / create new
    session = AsyncMock()
    session.scalar.side_effect = [None]
    with (
        patch(
            "app.features.leagues.direct_invitations.service.require_league_admin",
            new_callable=AsyncMock,
        ),
        pytest.raises(DirectInvitationNotFriends),
    ):
        await league_di.send_direct_invitation(session, 1, 10, 2)
    session.rollback.assert_awaited_once()

    session = AsyncMock()
    session.scalar.side_effect = [2, True]
    with (
        patch(
            "app.features.leagues.direct_invitations.service.require_league_admin",
            new_callable=AsyncMock,
        ),
        pytest.raises(DirectInvitationAlreadyMember),
    ):
        await league_di.send_direct_invitation(session, 1, 10, 2)

    session = AsyncMock()
    session.scalar.side_effect = [2, False, None, 55]
    with (
        patch(
            "app.features.leagues.direct_invitations.service.require_league_admin",
            new_callable=AsyncMock,
        ),
        patch(
            "app.features.leagues.direct_invitations.record_notification",
            new_callable=AsyncMock,
        ) as rec_mock,
        patch(
            "app.features.leagues.direct_invitations._serialize_invitation",
            new_callable=AsyncMock,
            return_value=SimpleNamespace(id=55),
        ),
    ):
        created = await league_di.send_direct_invitation(session, 1, 10, 2)
    assert created.id == 55
    rec_mock.assert_awaited_once()
    session.commit.assert_awaited_once()

    # list_incoming_invitations & get_incoming_invitation
    session = AsyncMock()
    session.scalars.return_value = Mock(all=Mock(return_value=[55]))
    with patch(
        "app.features.leagues.direct_invitations._serialize_invitation",
        new_callable=AsyncMock,
        return_value=SimpleNamespace(id=55),
    ):
        assert len(await league_di.list_incoming_invitations(session, 2)) == 1

    session = AsyncMock()
    session.scalar.return_value = 999
    with pytest.raises(DirectInvitationNotFound):
        await league_di.get_incoming_invitation(session, 2, 55)

    # accept_direct_invitation & decline_direct_invitation
    now = datetime.now(UTC)
    session = AsyncMock()
    session.scalar.side_effect = [10, False]
    session.execute.side_effect = [
        Mock(
            mappings=Mock(
                return_value=Mock(
                    one_or_none=Mock(
                        return_value={
                            "id": 55,
                            "league_id": 10,
                            "inviter_id": 1,
                            "status": "pending",
                            "created_at": now,
                            "responded_at": None,
                        }
                    )
                )
            )
        ),
        Mock(),
        Mock(),
        Mock(),
    ]
    with (
        patch(
            "app.features.leagues.direct_invitations.record_notification",
            new_callable=AsyncMock,
        ),
        patch(
            "app.features.leagues.direct_invitations.service.get_league",
            new_callable=AsyncMock,
            return_value=SimpleNamespace(id=10),
        ),
    ):
        detail = await league_di.accept_direct_invitation(session, 2, 55)
    assert detail.id == 10
    session.commit.assert_awaited_once()

    session = AsyncMock()
    session.execute.return_value = Mock(
        mappings=Mock(
            return_value=Mock(
                one_or_none=Mock(return_value={"id": 55, "status": "accepted", "responded_at": now})
            )
        )
    )
    with pytest.raises(DirectInvitationClosed):
        await league_di.decline_direct_invitation(session, 2, 55)

    session = AsyncMock()
    session.execute.return_value = Mock(
        mappings=Mock(
            return_value=Mock(
                one_or_none=Mock(return_value={"id": 55, "status": "pending", "responded_at": None})
            )
        )
    )
    await league_di.decline_direct_invitation(session, 2, 55)
    session.commit.assert_awaited_once()


@pytest.mark.anyio
async def test_jam_direct_invitations_service_flows():
    from datetime import UTC, datetime, timedelta

    from app.features.jams import direct_invitations as jam_di

    future = datetime.now(UTC) + timedelta(hours=1)
    jam_row = SimpleNamespace(
        id=10, creator_id=1, title="Leg day", ended_at=None, expires_at=future
    )

    session = AsyncMock()
    session.execute.return_value = Mock(
        mappings=Mock(
            return_value=[
                {
                    "id": 2,
                    "display_name": "Bob",
                    "picture_blob_name": None,
                    "pending_invitation": True,
                }
            ]
        )
    )
    with (
        patch(
            "app.features.jams.direct_invitations.service._jam_row",
            new_callable=AsyncMock,
            return_value=jam_row,
        ),
        patch(
            "app.features.jams.direct_invitations.service._membership",
            new_callable=AsyncMock,
            return_value=SimpleNamespace(user_id=1),
        ),
        patch("app.features.jams.direct_invitations.service._is_open", return_value=True),
    ):
        friends = await jam_di.list_invitable_friends(session, 1, 10)
    assert len(friends) == 1
    assert friends[0].pending_invitation is True

    # send_direct_invitation
    session = AsyncMock()
    session.scalar.side_effect = [2, None, 77]
    with (
        patch(
            "app.features.jams.direct_invitations.service._jam_row",
            new_callable=AsyncMock,
            return_value=jam_row,
        ),
        patch(
            "app.features.jams.direct_invitations.service._membership",
            new_callable=AsyncMock,
            side_effect=[SimpleNamespace(user_id=1), None],
        ),
        patch("app.features.jams.direct_invitations.service._is_open", return_value=True),
        patch(
            "app.features.jams.direct_invitations.record_notification", new_callable=AsyncMock
        ) as rec_mock,
        patch(
            "app.features.jams.direct_invitations._serialize_invitation",
            new_callable=AsyncMock,
            return_value=SimpleNamespace(id=77),
        ),
    ):
        created = await jam_di.send_direct_invitation(session, 1, 10, 2)
    assert created.id == 77
    rec_mock.assert_awaited_once()
    session.commit.assert_awaited_once()

    # list_incoming_invitations & get_incoming_invitation
    session = AsyncMock()
    session.scalars.return_value = Mock(all=Mock(return_value=[77]))
    with patch(
        "app.features.jams.direct_invitations._serialize_invitation",
        new_callable=AsyncMock,
        return_value=SimpleNamespace(id=77),
    ):
        assert len(await jam_di.list_incoming_invitations(session, 2)) == 1

    session = AsyncMock()
    session.scalar.return_value = 999
    with pytest.raises(JamDirectInvitationNotFound):
        await jam_di.get_incoming_invitation(session, 2, 77)

    # accept_direct_invitation & decline_direct_invitation
    session = AsyncMock()
    session.execute.return_value = Mock(
        mappings=Mock(
            return_value=Mock(
                one_or_none=Mock(
                    return_value={
                        "id": 77,
                        "jam_id": 10,
                        "status": "pending",
                        "responded_at": None,
                    }
                )
            )
        )
    )
    with (
        patch(
            "app.features.jams.direct_invitations.service._jam_row",
            new_callable=AsyncMock,
            return_value=jam_row,
        ),
        patch(
            "app.features.jams.direct_invitations.service._membership",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "app.features.jams.direct_invitations.service._require_joinable", new_callable=AsyncMock
        ),
        patch(
            "app.features.jams.direct_invitations.service._detail",
            new_callable=AsyncMock,
            return_value=SimpleNamespace(id=10),
        ),
    ):
        detail = await jam_di.accept_direct_invitation(session, 2, 77)
    assert detail.id == 10
    session.commit.assert_awaited_once()

    session = AsyncMock()
    session.execute.return_value = Mock(
        mappings=Mock(
            return_value=Mock(
                one_or_none=Mock(
                    return_value={"id": 77, "status": "accepted", "responded_at": future}
                )
            )
        )
    )
    with pytest.raises(JamDirectInvitationClosed):
        await jam_di.decline_direct_invitation(session, 2, 77)

    session = AsyncMock()
    session.execute.return_value = Mock(
        mappings=Mock(
            return_value=Mock(
                one_or_none=Mock(return_value={"id": 77, "status": "pending", "responded_at": None})
            )
        )
    )
    await jam_di.decline_direct_invitation(session, 2, 77)
    session.commit.assert_awaited_once()


@pytest.mark.anyio
async def test_main_shutdown_and_round_closer_loop():
    task = asyncio.create_task(asyncio.sleep(10))
    application = SimpleNamespace(
        state=SimpleNamespace(
            push_sender=SimpleNamespace(close=AsyncMock()),
            blob_storage=SimpleNamespace(close=AsyncMock()),
            engine=SimpleNamespace(dispose=AsyncMock()),
        )
    )
    await app_main._shutdown_application(application, task)
    assert task.cancelled()
    application.state.push_sender.close.assert_awaited_once()
    application.state.blob_storage.close.assert_awaited_once()
    application.state.engine.dispose.assert_awaited_once()


@pytest.mark.anyio
async def test_read_saved_result_paths():
    session = AsyncMock()
    session.execute.return_value = Mock(one_or_none=Mock(return_value=None))
    with pytest.raises(LeagueNotFound):
        await league_results.read_saved_result(session, 1, 99, penalty=False)

    snapshot = {
        "start_at": "2026-12-01T00:00:00Z",
        "end_at": "2026-12-07T23:59:59Z",
        "standings": [{"user_id": 1, "score": "100", "position": 1}],
        "loser_user_ids": [1],
        "penalty_options": ["50 burpees"],
        "selected_penalty_index": 0,
    }
    session.execute.return_value = Mock(
        one_or_none=Mock(return_value=SimpleNamespace(league_id=5, snapshot=snapshot))
    )
    with patch(
        "app.features.leagues.results.lock_league",
        new_callable=AsyncMock,
        return_value=SimpleNamespace(name="Alpha"),
    ):
        res = await league_results.read_saved_result(session, 1, 7, penalty=True)
    assert res["league_name"] == "Alpha"
    assert res["penalty"] == "50 burpees"
