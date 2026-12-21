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


@pytest.mark.anyio
async def test_metrics_for_with_workouts_targets_and_measurements():
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    session = AsyncMock()
    sessions_res = MagicMock()
    sessions_res.mappings.return_value.all.return_value = [
        SimpleNamespace(
            id=10, activity_type="gym", started_at=now - timedelta(days=1), ended_at=now
        )
    ]
    sets_res = MagicMock()
    sets_res.mappings.return_value.all.return_value = [SimpleNamespace(weight_kg=50, reps=10)]
    target_res = MagicMock()
    target_res.mappings.return_value.one_or_none.return_value = {
        "calories": 2000,
        "protein": 150,
        "carbohydrates": 200,
        "fats": 60,
    }
    meas_res = MagicMock()
    meas_res.mappings.return_value.all.return_value = [
        {"date": now.date(), "weight_kg": 72.0},
    ]
    session.execute.side_effect = [sessions_res, sets_res, target_res, meas_res]
    session.scalar.return_value = "lose_fat"

    nutrition = {
        "items": [{"id": 1}],
        "calories": 2200,
        "protein": 140,
        "carbohydrates": 220,
        "fats": 70,
    }
    with patch(
        "app.features.trainer.router.get_nutrition_day", new=AsyncMock(return_value=nutrition)
    ):
        metrics = await metrics_for(session, 1, ZoneInfo("UTC"))

    assert metrics["objective"] == "lose_fat"
    assert metrics["nutrition_targets"]["calories"] == 2000.0
    assert metrics["body_weight_measurements"][0]["weight_kg"] == 72.0
    assert any(w["volume_kg_reps"] == 500.0 for w in metrics["weeks"])


@pytest.mark.anyio
async def test_analyze_calls_openai_and_persists():
    import json

    from fastapi import HTTPException

    session = AsyncMock()
    session.scalar.return_value = None
    req_no_key = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(settings=SimpleNamespace(openai_api_key=None)))
    )
    with pytest.raises(HTTPException) as err:
        await analyze(
            Input(question="weight_loss", language="es", timezone="UTC", request_id=uuid4()),
            SimpleNamespace(id=1),
            session,
            req_no_key,
        )
    assert err.value.status_code == 503

    req_bad_tz = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                settings=SimpleNamespace(
                    openai_api_key=SimpleNamespace(get_secret_value=lambda: "sk-test"),
                    openai_model="gpt-5.6-luna",
                )
            )
        )
    )
    with pytest.raises(HTTPException) as err:
        await analyze(
            Input(question="weight_loss", language="es", timezone="Bad/Zone", request_id=uuid4()),
            SimpleNamespace(id=1),
            session,
            req_bad_tz,
        )
    assert err.value.status_code == 422

    answer_payload = json.dumps(
        {
            "assessment": "Too many calories.",
            "solution": "Eat 1900 kcal.",
            "data_quality": "30 days logged.",
        }
    )
    fake_resp = MagicMock()
    fake_resp.json.return_value = {
        "status": "completed",
        "output": [{"content": [{"type": "output_text", "text": answer_payload}]}],
    }
    fake_client = AsyncMock()
    fake_client.__aenter__.return_value = fake_client
    fake_client.__aexit__.return_value = None
    fake_client.post.return_value = fake_resp

    with (
        patch("app.features.trainer.router.metrics_for", new=AsyncMock(return_value={})),
        patch("app.features.trainer.router.httpx.AsyncClient", return_value=fake_client),
    ):
        session.refresh = AsyncMock()
        res = await analyze(
            Input(question="weight_loss", language="es", timezone="UTC", request_id=uuid4()),
            SimpleNamespace(id=1),
            session,
            req_bad_tz,
        )
    assert res["answer"]["assessment"] == "Too many calories."
    session.commit.assert_awaited()
