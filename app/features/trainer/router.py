"""Closed-question coaching: owned records, deterministic metrics, bounded AI analysis."""

import json
from datetime import UTC, datetime, time, timedelta
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column

from app.core.auth.dependencies import CurrentUser
from app.db.base import Base
from app.db.session import DatabaseSession
from app.features.goals.models import AccountObjective, body_measurement
from app.features.nutrition.models import nutrition_goal
from app.features.nutrition.service import get_nutrition_day
from app.features.subscriptions.service import (
    AgentAnswerLimitReachedError,
    ensure_agent_answer_allowed,
    record_agent_answer_usage,
)
from app.features.training.models import exercise_set, session_exercise, training_session


class Analysis(Base):
    __tablename__ = "trainer_analysis"
    __table_args__ = (sa.UniqueConstraint("user_id", "request_id"),)
    id: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(sa.ForeignKey("users.id", ondelete="CASCADE"))
    request_id: Mapped[UUID] = mapped_column(sa.Uuid)
    question: Mapped[str] = mapped_column(sa.String(30))
    language: Mapped[str] = mapped_column(sa.String(2))
    metrics: Mapped[dict] = mapped_column(JSONB)
    answer: Mapped[dict] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now()
    )


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    assessment: str = Field(max_length=450)
    solution: str = Field(max_length=350)
    data_quality: str = Field(max_length=160)


class Input(BaseModel):
    question: Literal["weight_loss", "muscle_gain"]
    language: Literal["es", "en"]
    timezone: str = Field(max_length=100)
    request_id: UUID


def serialize(row):
    return {
        "id": row.id,
        "question": row.question,
        "language": row.language,
        "created_at": row.created_at,
        "answer": row.answer,
        "metrics": row.metrics,
    }


async def metrics_for(session, user_id, timezone):
    now = datetime.now(UTC)
    today = now.astimezone(timezone).date()
    start = today - timedelta(days=29)
    daily = []
    for offset in range(30):
        day = start + timedelta(days=offset)
        nutrition = await get_nutrition_day(session, user_id, day)
        daily.append(
            {
                "date": day.isoformat(),
                "food_entries": len(nutrition["items"]),
                **{
                    k: round(float(nutrition[k]), 2)
                    for k in ("calories", "protein", "carbohydrates", "fats")
                },
            }
        )
    rows = (
        (
            await session.execute(
                sa.select(training_session).where(
                    training_session.c.user_id == user_id,
                    training_session.c.started_at >= datetime.combine(start, time.min, timezone),
                    training_session.c.started_at <= now,
                    training_session.c.ended_at.is_not(None),
                    training_session.c.ended_at <= now,
                )
            )
        )
        .mappings()
        .all()
    )
    weeks = []
    for index in range(5):
        week_start = start + timedelta(days=index * 7)
        selected = [
            r
            for r in rows
            if week_start
            <= r.started_at.astimezone(timezone).date()
            < week_start + timedelta(days=7)
        ]
        ids = [r.id for r in selected]
        sets = (
            (
                await session.execute(
                    sa.select(exercise_set)
                    .join(
                        session_exercise,
                        exercise_set.c.session_exercise_id == session_exercise.c.id,
                    )
                    .where(
                        session_exercise.c.session_id.in_(ids), exercise_set.c.completed.is_(True)
                    )
                )
            )
            .mappings()
            .all()
            if ids
            else []
        )
        weeks.append(
            {
                "days": min(7, (today - week_start).days + 1),
                "sessions": len(selected),
                "strength_sessions": sum(r.activity_type == "gym" for r in selected),
                "minutes": round(
                    sum((r.ended_at - r.started_at).total_seconds() / 60 for r in selected), 1
                ),
                "completed_sets": len(sets),
                "volume_kg_reps": round(
                    sum(float(s.weight_kg or 0) * (s.reps or 0) for s in sets), 2
                ),
            }
        )
    logged = [d for d in daily if d["food_entries"]]
    target = (
        (
            await session.execute(
                sa.select(nutrition_goal).where(nutrition_goal.c.user_id == user_id)
            )
        )
        .mappings()
        .one_or_none()
    )
    measurements = (
        (
            await session.execute(
                sa.select(body_measurement.c.date, body_measurement.c.weight_kg)
                .where(
                    body_measurement.c.user_id == user_id,
                    body_measurement.c.date >= start,
                    body_measurement.c.date <= today,
                    body_measurement.c.weight_kg.is_not(None),
                )
                .order_by(body_measurement.c.date, body_measurement.c.id)
            )
        )
        .mappings()
        .all()
    )
    for day in daily:
        day["target_percent"] = {
            k: round(day[k] / float(target[k]) * 100, 1)
            if target and target[k] and day["food_entries"]
            else None
            for k in ("calories", "protein", "carbohydrates", "fats")
        }
    return {
        "start": start.isoformat(),
        "end": today.isoformat(),
        "timezone": str(timezone),
        "today_partial": True,
        "daily_nutrition": daily,
        "weeks": weeks,
        "food_days_logged": len(logged),
        "food_coverage_percent": round(len(logged) / 30 * 100, 1),
        "daily_averages_on_logged_days": {
            k: round(sum(d[k] for d in logged) / len(logged), 2) if logged else None
            for k in ("calories", "protein", "carbohydrates", "fats")
        },
        "objective": await session.scalar(
            sa.select(AccountObjective.objective).where(AccountObjective.user_id == user_id)
        ),
        "nutrition_targets": {
            k: float(target[k]) for k in ("calories", "protein", "carbohydrates", "fats")
        }
        if target
        else None,
        "body_weight_measurements": [
            {"date": row["date"].isoformat(), "weight_kg": round(float(row["weight_kg"]), 2)}
            for row in measurements
        ],
    }


router = APIRouter(prefix="/me/trainer", tags=["trainer"])


@router.get("/history")
async def history(user: CurrentUser, session: DatabaseSession):
    rows = (
        await session.scalars(
            sa.select(Analysis)
            .where(Analysis.user_id == user.id)
            .order_by(Analysis.id.desc())
            .limit(50)
        )
    ).all()
    return [serialize(row) for row in reversed(rows)]


@router.post("/analyze")
async def analyze(data: Input, user: CurrentUser, session: DatabaseSession, request: Request):
    existing = await session.scalar(
        sa.select(Analysis).where(
            Analysis.user_id == user.id, Analysis.request_id == data.request_id
        )
    )
    if existing:
        return serialize(existing)
    settings = request.app.state.settings
    if not settings.openai_api_key:
        raise HTTPException(503, "Trainer is not configured")
    try:
        timezone = ZoneInfo(data.timezone)
    except ZoneInfoNotFoundError:
        raise HTTPException(422, "Invalid timezone") from None
    try:
        await ensure_agent_answer_allowed(session, user.id, settings)
    except AgentAnswerLimitReachedError:
        raise HTTPException(
            402,
            {
                "code": "agent_answer_limit_reached",
                "message": "Free AI trainer message limit reached",
            },
        ) from None
    metrics = await metrics_for(session, user.id, timezone)
    await session.commit()
    instructions = (
        "You are Ronnie, an energetic, direct, no-nonsense personal fitness and nutrition coach "
        "interpreting only the supplied precomputed metrics. Speak like a real gym coach: give a "
        "clear, decisive verdict first, then concrete next steps, and you may drop a brief "
        "catchphrase like 'LIGHTWEIGHT BABY!!!' or 'YEAH BUDDY!' at the end of solution for "
        "motivation. Do not hedge or sound timid in assessment or solution. "
        "STRICT BREVITY: assessment is at most 2 sentences and 450 characters; start directly with "
        "the main reason backed by at most two key numbers. Solution is at most 2 short "
        "actionable sentences and 350 characters. Data_quality is one short sentence of at most "
        "160 characters. Never repeat facts across fields or list every metric. "
        "For weight_loss: if calorie intake exceeds the target and/or weight is flat or rising, "
        "state plainly that they are not losing weight because they are eating more calories "
        "than needed (and/or not training enough if sessions are low) and tell them to bring "
        "intake down to the target and hit 3-5 sessions/week. "
        "For muscle_gain: if intake/protein is below target and/or strength training is low, "
        "state plainly that they are not gaining muscle because they are not eating enough "
        "and/or not training enough (sessions or strength volume), and tell them to hit their "
        "calorie/protein targets and train consistently 3-5 sessions/week. "
        "Use supplied body-weight measurements when present to cite the observed trend; do not "
        "invent a trend when measurements are absent. Missing food logs mean unknown intake, "
        "not zero intake; today is partial; rest days are normal. Keep any data caveats strictly "
        "in data_quality. "
        "Respond in the requested language (Spanish for 'es', English for 'en'). "
        "Do not prescribe extreme diets, invent numbers, calculate new metrics, change user "
        "targets, or make medical diagnoses. Return only the requested JSON schema."
    )
    schema = {
        "type": "object",
        "properties": {
            k: {"type": "string", "maxLength": limit}
            for k, limit in (("assessment", 450), ("solution", 350), ("data_quality", 160))
        },
        "required": ["assessment", "solution", "data_quality"],
        "additionalProperties": False,
    }
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.post(
                "https://api.openai.com/v1/responses",
                headers={"Authorization": f"Bearer {settings.openai_api_key.get_secret_value()}"},
                json={
                    "model": settings.openai_model,
                    "store": False,
                    "instructions": instructions,
                    "input": json.dumps(
                        {"question": data.question, "language": data.language, "metrics": metrics}
                    ),
                    "max_output_tokens": 2000,
                    "reasoning": {"effort": "low"},
                    "text": {
                        "format": {
                            "type": "json_schema",
                            "name": "trainer_analysis",
                            "strict": True,
                            "schema": schema,
                        }
                    },
                },
            )
        response.raise_for_status()
        payload = response.json()
        if payload.get("status") != "completed":
            raise ValueError("Incomplete response")
        text = "".join(
            c.get("text", "")
            for o in payload.get("output", [])
            for c in o.get("content", [])
            if c.get("type") == "output_text"
        )
        answer = Answer.model_validate_json(text)
    except httpx.HTTPError, ValueError, KeyError:
        raise HTTPException(502, "Trainer analysis unavailable; please retry") from None
    row = Analysis(
        user_id=user.id,
        request_id=data.request_id,
        question=data.question,
        language=data.language,
        metrics=metrics,
        answer=answer.model_dump(),
    )
    try:
        await record_agent_answer_usage(session, user.id, settings)
    except AgentAnswerLimitReachedError:
        await session.rollback()
        raise HTTPException(
            402,
            {
                "code": "agent_answer_limit_reached",
                "message": "Free AI trainer message limit reached",
            },
        ) from None
    session.add(row)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        existing = await session.scalar(
            sa.select(Analysis).where(
                Analysis.user_id == user.id, Analysis.request_id == data.request_id
            )
        )
        if existing:
            return serialize(existing)
        raise
    await session.refresh(row)
    return serialize(row)
