"""Seed 30 days of muscle-gain coaching demo data for a specified user.

Demonstrates the `muscle_gain` trAIner use case ("Why am I not gaining muscle?"):
- Objective set to `build_muscle` with a 2,700 kcal / 160 g protein daily target.
- 30 days of logged meals below calorie and protein targets (~1,550 kcal/day).
- Gradually declining body-weight measurements (70.0 -> 68.8 kg over 4 weeks).
- Low-frequency, low-volume gym sessions (2 short sessions/week, light loads).

Usage:
    uv run python scripts/seed_trainer_muscle_gain.py \\
        --user-id 2 \\
        --database-url "postgresql://user:pass@host:5432/dbname?sslmode=require"
"""

from __future__ import annotations

import argparse
import asyncio
import os
from datetime import UTC, date, datetime, time, timedelta

import sqlalchemy as sa
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import DatabaseSettings

MEALS: dict[str, list[tuple[str, float]]] = {
    "breakfast": [
        ("Rolled oats", 50),
        ("Skimmed milk", 200),
        ("Banana", 100),
    ],
    "lunch": [
        ("White rice, dry", 80),
        ("Chicken breast, raw", 130),
        ("Olive oil", 10),
        ("Tomato", 150),
    ],
    "snack": [
        ("Apple", 150),
        ("Greek yogurt, plain", 125),
    ],
    "dinner": [
        ("Tuna, canned in water", 110),
        ("Potato, boiled", 180),
        ("Broccoli", 150),
        ("Olive oil", 10),
    ],
}


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Seed 30 days of muscle-gain nutrition and workout data for a user."
    )
    parser.add_argument("--user-id", type=int, required=True, help="Target users.id to seed.")
    parser.add_argument(
        "--database-url",
        default=os.environ.get("DATABASE_URL"),
        help="PostgreSQL connection URL (falls back to DATABASE_URL env var).",
    )
    args = parser.parse_args()
    if not args.database_url:
        parser.error("--database-url is required when DATABASE_URL is not set.")
    return args


async def _food_ids_by_name(session: AsyncSession, names: set[str]) -> dict[str, int]:
    rows = (
        await session.execute(
            sa.text(
                "SELECT name, id FROM food "
                "WHERE user_id IS NULL AND is_active = true AND name = ANY(:names)"
            ),
            {"names": sorted(names)},
        )
    ).all()
    mapping = {row[0]: int(row[1]) for row in rows}
    missing = sorted(names - set(mapping))
    if missing:
        raise SystemExit(
            f"Missing catalog foods ({', '.join(missing)}). "
            "Run `python -m app.features.nutrition.seed` first."
        )
    return mapping


async def _seed_goals_and_weights(session: AsyncSession, *, user_id: int, today: date) -> None:
    weights = [
        (today - timedelta(days=28), 70.0),
        (today - timedelta(days=21), 69.7),
        (today - timedelta(days=14), 69.4),
        (today - timedelta(days=7), 69.1),
        (today, 68.8),
    ]
    await session.execute(
        sa.text(
            "INSERT INTO account_objective (user_id, objective) VALUES (:uid, 'build_muscle') "
            "ON CONFLICT (user_id) DO UPDATE SET objective = 'build_muscle', updated_at = now()"
        ),
        {"uid": user_id},
    )
    await session.execute(
        sa.text(
            "INSERT INTO physical_goal "
            "(user_id, goal_type, target_value, target_metric, start_date, target_date) "
            "VALUES (:uid, 'build_muscle', 75.0, 'weight_kg', :sd, :td) "
            "ON CONFLICT (user_id, goal_type, target_metric) DO UPDATE "
            "SET target_value = 75.0, start_date = :sd, target_date = :td, completed_at = NULL"
        ),
        {"uid": user_id, "sd": today - timedelta(days=28), "td": today + timedelta(days=60)},
    )
    await session.execute(
        sa.text(
            "INSERT INTO nutrition_goal "
            "(user_id, objective, calories, protein, carbohydrates, fats) "
            "VALUES (:uid, 'build_muscle', 2700, 160, 350, 75) "
            "ON CONFLICT (user_id) DO UPDATE "
            "SET objective = 'build_muscle', calories = 2700, protein = 160, "
            "carbohydrates = 350, fats = 75"
        ),
        {"uid": user_id},
    )
    await session.execute(
        sa.text("DELETE FROM body_measurement WHERE user_id = :uid"),
        {"uid": user_id},
    )
    for d, w in weights:
        await session.execute(
            sa.text(
                "INSERT INTO body_measurement (user_id, date, height_cm, weight_kg) "
                "VALUES (:uid, :d, 175.0, :w)"
            ),
            {"uid": user_id, "d": d, "w": w},
        )
    await session.execute(
        sa.text("UPDATE profiles SET weight_kg = :w WHERE user_id = :uid"),
        {"uid": user_id, "w": weights[-1][1]},
    )


async def _seed_meals(
    session: AsyncSession,
    *,
    user_id: int,
    food_ids: dict[str, int],
    start: date,
    today: date,
) -> None:
    await session.execute(
        sa.text(
            "DELETE FROM meal_item WHERE meal_id IN ("
            "SELECT m.id FROM meal m JOIN nutrition_day nd ON nd.id = m.nutrition_day_id "
            "WHERE nd.user_id = :uid AND nd.date >= :start AND nd.date <= :today)"
        ),
        {"uid": user_id, "start": start, "today": today},
    )
    await session.execute(
        sa.text(
            "DELETE FROM meal WHERE nutrition_day_id IN ("
            "SELECT id FROM nutrition_day "
            "WHERE user_id = :uid AND date >= :start AND date <= :today)"
        ),
        {"uid": user_id, "start": start, "today": today},
    )
    await session.execute(
        sa.text(
            "DELETE FROM nutrition_day WHERE user_id = :uid AND date >= :start AND date <= :today"
        ),
        {"uid": user_id, "start": start, "today": today},
    )
    for offset in range(30):
        day = start + timedelta(days=offset)
        nd_id = await session.scalar(
            sa.text("INSERT INTO nutrition_day (user_id, date) VALUES (:uid, :d) RETURNING id"),
            {"uid": user_id, "d": day},
        )
        for meal_type, items in MEALS.items():
            meal_id = await session.scalar(
                sa.text(
                    "INSERT INTO meal (nutrition_day_id, meal_type) VALUES (:nd, :mt) RETURNING id"
                ),
                {"nd": nd_id, "mt": meal_type},
            )
            for name, grams in items:
                await session.execute(
                    sa.text(
                        "INSERT INTO meal_item (meal_id, food_id, quantity_grams) "
                        "VALUES (:mid, :fid, :g)"
                    ),
                    {"mid": meal_id, "fid": food_ids[name], "g": grams},
                )


async def _seed_low_volume_workouts(
    session: AsyncSession, *, user_id: int, start: date, today: date
) -> None:
    ex_ids = list(
        await session.scalars(
            sa.text(
                "SELECT id FROM exercise WHERE user_id IS NULL AND activity_type = 'gym' "
                "ORDER BY id LIMIT 2"
            )
        )
    )
    if len(ex_ids) < 2:
        raise SystemExit(
            "At least 2 catalog gym exercises are required. "
            "Run `python -m app.features.training.seed --dataset <path>` first."
        )
    start_dt = datetime.combine(start, time.min, UTC)
    await session.execute(
        sa.text(
            "DELETE FROM exercise_set WHERE session_exercise_id IN ("
            "SELECT se.id FROM session_exercise se "
            "JOIN training_session ts ON ts.id = se.session_id "
            "WHERE ts.user_id = :uid AND ts.started_at >= :start_dt)"
        ),
        {"uid": user_id, "start_dt": start_dt},
    )
    await session.execute(
        sa.text(
            "DELETE FROM session_exercise WHERE session_id IN ("
            "SELECT id FROM training_session WHERE user_id = :uid AND started_at >= :start_dt)"
        ),
        {"uid": user_id, "start_dt": start_dt},
    )
    await session.execute(
        sa.text("DELETE FROM training_session WHERE user_id = :uid AND started_at >= :start_dt"),
        {"uid": user_id, "start_dt": start_dt},
    )
    workout_days = [
        today - timedelta(days=27),
        today - timedelta(days=24),
        today - timedelta(days=20),
        today - timedelta(days=17),
        today - timedelta(days=13),
        today - timedelta(days=10),
        today - timedelta(days=6),
        today - timedelta(days=3),
    ]
    for wd in workout_days:
        started = datetime.combine(wd, time(18, 0), UTC)
        ended = started + timedelta(minutes=35)
        ts_id = await session.scalar(
            sa.text(
                "INSERT INTO training_session "
                "(user_id, activity_type, started_at, ended_at, title) "
                "VALUES (:uid, 'gym', :s, :e, 'Short gym session') RETURNING id"
            ),
            {"uid": user_id, "s": started, "e": ended},
        )
        for order, ex_id in enumerate(ex_ids, start=1):
            se_id = await session.scalar(
                sa.text(
                    "INSERT INTO session_exercise (session_id, exercise_id, exercise_order) "
                    "VALUES (:ts, :ex, :ord) RETURNING id"
                ),
                {"ts": ts_id, "ex": int(ex_id), "ord": order},
            )
            for set_num in range(1, 4):
                await session.execute(
                    sa.text(
                        "INSERT INTO exercise_set "
                        "(session_exercise_id, set_number, reps, weight_kg, completed) "
                        "VALUES (:se, :sn, 10, 20.0, true)"
                    ),
                    {"se": se_id, "sn": set_num},
                )


async def seed(*, user_id: int, database_url: str) -> None:
    db_settings = DatabaseSettings(database_url=SecretStr(database_url))
    engine = create_async_engine(
        db_settings.database_connection_url(),
        connect_args=db_settings.database_connect_args(),
        pool_pre_ping=True,
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    today = datetime.now(UTC).date()
    start = today - timedelta(days=29)
    try:
        async with sessions() as session, session.begin():
            exists = await session.scalar(
                sa.text("SELECT id FROM users WHERE id = :uid"), {"uid": user_id}
            )
            if exists is None:
                raise SystemExit(f"User {user_id} does not exist in users table.")

            food_names = {name for items in MEALS.values() for name, _ in items}
            food_ids = await _food_ids_by_name(session, food_names)

            await _seed_goals_and_weights(session, user_id=user_id, today=today)
            await _seed_meals(session, user_id=user_id, food_ids=food_ids, start=start, today=today)
            await _seed_low_volume_workouts(session, user_id=user_id, start=start, today=today)
    finally:
        await engine.dispose()
    print(
        f"Seeded muscle-gain trAIner demo data (30 days of meals + 8 short sessions) "
        f"for user {user_id}."
    )


if __name__ == "__main__":
    cli_args = _parse_args()
    asyncio.run(seed(user_id=cli_args.user_id, database_url=cli_args.database_url))
