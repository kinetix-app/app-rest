from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from app.features.trainer.router import Input, analyze, history, metrics_for


def test_closed_questions_and_languages():
    with pytest.raises(ValidationError):
        Input(question="free text", language="es", timezone="UTC", request_id=uuid4())


@pytest.mark.anyio
async def test_empty_days_are_unknown_and_window_has_fourteen_days():
    session = AsyncMock()
    result = MagicMock()
    result.mappings.return_value.all.return_value = []
    result.mappings.return_value.one_or_none.return_value = None
    session.execute.return_value = result
    session.scalar.return_value = None
    nutrition = {"items": [], "calories": 0, "protein": 0, "carbohydrates": 0, "fats": 0}
    with patch(
        "app.features.trainer.router.get_nutrition_day", new=AsyncMock(return_value=nutrition)
    ):
        metrics = await metrics_for(session, 20, ZoneInfo("Europe/Madrid"))
    assert len(metrics["daily_nutrition"]) == 30
    assert metrics["food_coverage_percent"] == 0
    assert metrics["daily_averages_on_logged_days"]["calories"] is None
    assert metrics["weeks"][0]["sessions"] == 0


@pytest.mark.anyio
async def test_history_is_account_scoped():
    session = AsyncMock()
    session.scalars.return_value = MagicMock()
    session.scalars.return_value.all.return_value = []
    assert await history(SimpleNamespace(id=20), session) == []
    assert session.scalars.call_args.args[0].compile().params["user_id_1"] == 20


@pytest.mark.anyio
async def test_retry_reuses_saved_answer_without_calling_provider():
    row = SimpleNamespace(
        id=1, question="weight_loss", language="es", created_at="now", answer={}, metrics={}
    )
    session = AsyncMock()
    session.scalar.return_value = row
    result = await analyze(
        Input(question="weight_loss", language="es", timezone="UTC", request_id=uuid4()),
        SimpleNamespace(id=20),
        session,
        None,
    )
    assert result["id"] == 1
    session.commit.assert_not_awaited()
