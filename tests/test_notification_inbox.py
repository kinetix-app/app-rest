"""Inbox authorization and transaction boundaries without a push device."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql

from app.features.notifications.inbox import read_all, read_one, record_notification


@pytest.mark.anyio
async def test_event_is_stored_without_push_and_committed_with_event():
    session = Mock()
    session.commit = AsyncMock()
    await record_notification(session, 20, 10, "post_comment", 30)
    stored = session.add.call_args.args[0]
    assert (stored.user_id, stored.actor_id, stored.target_id) == (20, 10, 30)
    session.commit.assert_not_awaited()


@pytest.mark.anyio
async def test_self_interaction_does_not_notify():
    session = Mock()
    await record_notification(session, 10, 10, "post_like", 30)
    session.add.assert_not_called()


@pytest.mark.anyio
async def test_read_other_accounts_notification_returns_not_found():
    session = AsyncMock()
    session.execute.return_value = Mock()
    session.execute.return_value.scalar_one_or_none.return_value = None
    with pytest.raises(HTTPException) as error:
        await read_one(99, SimpleNamespace(id=20), session)
    assert error.value.status_code == 404
    statement = session.execute.call_args.args[0]
    params = statement.compile(dialect=postgresql.dialect()).params
    assert params["user_id_1"] == 20
    assert params["id_1"] == 99
    session.commit.assert_not_awaited()


@pytest.mark.anyio
async def test_mark_all_is_owned_and_preserves_existing_read_dates():
    session = AsyncMock()
    await read_all(SimpleNamespace(id=20), session)
    statement = session.execute.call_args.args[0]
    compiled = statement.compile(dialect=postgresql.dialect())
    assert compiled.params["user_id_1"] == 20
    assert "read_at IS NULL" in str(compiled)
    session.commit.assert_awaited_once()
