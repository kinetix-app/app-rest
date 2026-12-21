"""Seed idempotent AI-trainer demo data for designated production/staging demo accounts.

Mirrors `scripts/seed_trainer_poc_demo.py` for production or staging databases:
- Targets explicit `--weight-loss-user-id` and/or `--muscle-gain-user-id` accounts
  (instead of hardcoded local users 1 and 2).
- Uses the configured `DATABASE_URL` environment variable (or `--database-url`).
- Requires `--production` to confirm destructive 30-day replacement on the target
  demo account(s) (or `--dry-run` to validate connectivity and prerequisites safely).

Usage:
    # Dry-run validation against the configured DATABASE_URL:
    uv run python scripts/seed_trainer_prod_demo.py \\
        --weight-loss-user-id 18 \\
        --muscle-gain-user-id 22 \\
        --dry-run

    # Apply to designated production demo accounts:
    uv run python scripts/seed_trainer_prod_demo.py \\
        --weight-loss-user-id 18 \\
        --muscle-gain-user-id 22 \\
        --production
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

WEIGHT_LOSS_MEALS: dict[str, list[tuple[str, float]]] = {
    "breakfast": [
        ("Rolled oats", 80),
        ("Skimmed milk", 250),
        ("Banana", 120),
        ("Almonds", 25),
    ],
    "lunch": [
        ("White rice, dry", 120),
        ("Chicken breast, raw", 200),
        ("Olive oil", 20),
        ("Tomato", 150),
    ],
    "snack": [
        ("Greek yogurt, plain", 200),
        ("Wholemeal bread", 60),
    ],
    "dinner": [
        ("Salmon, raw", 150),
        ("Potato, boiled", 160),
    ],
}

MUSCLE_GAIN_MEALS: dict[str, list[tuple[str, float]]] = {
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
        description=(
            "Production-safe mirror of seed_trainer_poc_demo.py for explicit user ID(s) "
            "using the configured DATABASE_URL connection string."
        )
    )
    parser.add_argument(
        "--weight-loss-user-id",
        type=int,
        default=None,
        help=(
            "Target users.id to seed with the weight-loss scenario "
            "(calorie surplus, rising weight)."
        ),
    )
    parser.add_argument(
        "--muscle-gain-user-id",
        type=int,
        default=None,
        help="Target users.id to seed with the muscle-gain scenario (deficit, low gym volume).",
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="PostgreSQL connection URL (defaults to configured DATABASE_URL from env / .env).",
    )
    parser.add_argument(
        "--production",
        action="store_true",
        help="Required confirmation flag to write demo data into the target database.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate database connection, users, and catalog prerequisites without writing.",
    )
    args = parser.parse_args()
    if args.weight_loss_user_id is None and args.muscle_gain_user_id is None:
        parser.error("Specify at least one of --weight-loss-user-id or --muscle-gain-user-id.")
    if (
        args.weight_loss_user_id is not None
        and args.muscle_gain_user_id is not None
        and args.weight_loss_user_id == args.muscle_gain_user_id
    ):
        parser.error("--weight-loss-user-id and --muscle-gain-user-id must be different user IDs.")
    if not args.dry_run and not args.production:
        parser.error(
            "Pass --production to confirm writing demo data to the configured database, "
            "or --dry-run to validate without modifying data."
        )
    return args


def _resolve_db_settings(database_url: str | None) -> DatabaseSettings:
    if database_url:
        return DatabaseSettings(database_url=SecretStr(database_url))
    env_url = os.environ.get("DATABASE_URL")
    if env_url:
        return DatabaseSettings(database_url=SecretStr(env_url))
    return DatabaseSettings()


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


async def _seed_goals_and_weights(
    session: AsyncSession,
    *,
    user_id: int,
    objective: str,
    target_weight: float,
    calories: float,
    protein: float,
    carbs: float,
    fats: float,
    weights: list[tuple[date, float]],
    today: date,
) -> None:
    await session.execute(
        sa.text(
            "INSERT INTO account_objective (user_id, objective) VALUES (:uid, :obj) "
            "ON CONFLICT (user_id) DO UPDATE SET objective = :obj, updated_at = now()"
        ),
        {"uid": user_id, "obj": objective},
    )
    await session.execute(
        sa.text(
            "INSERT INTO physical_goal "
            "(user_id, goal_type, target_value, target_metric, start_date, target_date) "
            "VALUES (:uid, :obj, :tw, 'weight_kg', :sd, :td) "
            "ON CONFLICT (user_id, goal_type, target_metric) DO UPDATE "
            "SET target_value = :tw, start_date = :sd, target_date = :td, completed_at = NULL"
        ),
        {
            "uid": user_id,
            "obj": objective,
            "tw": target_weight,
            "sd": today - timedelta(days=28),
            "td": today + timedelta(days=60),
        },
    )
    await session.execute(
        sa.text(
            "INSERT INTO nutrition_goal "
            "(user_id, objective, calories, protein, carbohydrates, fats) "
            "VALUES (:uid, :obj, :cal, :pro, :carb, :fat) "
            "ON CONFLICT (user_id) DO UPDATE "
            "SET objective = :obj, calories = :cal, protein = :pro, "
            "carbohydrates = :carb, fats = :fat"
        ),
        {
            "uid": user_id,
            "obj": objective,
            "cal": calories,
            "pro": protein,
            "carb": carbs,
            "fat": fats,
        },
    )
    await session.execute(
        sa.text("DELETE FROM body_measurement WHERE user_id = :uid"),
        {"uid": user_id},
    )
    for d, w in weights:
        await session.execute(
            sa.text(
                "INSERT INTO body_measurement (user_id, date, height_cm, weight_kg) "
                "VALUES (:uid, :d, 161.0, :w)"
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
    meals: dict[str, list[tuple[str, float]]],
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
        for meal_type, items in meals.items():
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


async def _seed_muscle_gain_workouts(
    session: AsyncSession, *, user_id: int, ex_ids: list[int], start: date, today: date
) -> None:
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


async def seed(
    *,
    weight_loss_user_id: int | None,
    muscle_gain_user_id: int | None,
    database_url: str | None,
    dry_run: bool,
) -> None:
    db_settings = _resolve_db_settings(database_url)
    engine = create_async_engine(
        db_settings.database_connection_url(),
        connect_args=db_settings.database_connect_args(),
        pool_pre_ping=True,
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    today = datetime.now(UTC).date()
    start = today - timedelta(days=29)
    target_ids = {uid for uid in (weight_loss_user_id, muscle_gain_user_id) if uid is not None}

    try:
        async with sessions() as session, session.begin():
            existing_users = set(
                await session.scalars(
                    sa.text("SELECT id FROM users WHERE id = ANY(:ids)"),
                    {"ids": sorted(target_ids)},
                )
            )
            missing_users = sorted(target_ids - existing_users)
            if missing_users:
                raise SystemExit(
                    f"User ID(s) {missing_users} do not exist in users table. "
                    "Sign in with those demo accounts first."
                )

            food_names: set[str] = set()
            if weight_loss_user_id is not None:
                food_names.update(name for items in WEIGHT_LOSS_MEALS.values() for name, _ in items)
            if muscle_gain_user_id is not None:
                food_names.update(name for items in MUSCLE_GAIN_MEALS.values() for name, _ in items)
            food_ids = await _food_ids_by_name(session, food_names)

            ex_ids: list[int] = []
            if muscle_gain_user_id is not None:
                ex_ids = [
                    int(eid)
                    for eid in await session.scalars(
                        sa.text(
                            "SELECT id FROM exercise WHERE user_id IS NULL "
                            "AND activity_type = 'gym' ORDER BY id LIMIT 2"
                        )
                    )
                ]
                if len(ex_ids) < 2:
                    raise SystemExit(
                        "At least 2 catalog gym exercises are required. "
                        "Run `python -m app.features.training.seed --dataset <path>` first."
                    )

            if dry_run:
                print(
                    "[DRY-RUN] Verified connection, users, and catalog prerequisites. "
                    f"Would seed weight_loss={weight_loss_user_id}, "
                    f"muscle_gain={muscle_gain_user_id}."
                )
                return

            if weight_loss_user_id is not None:
                await _seed_goals_and_weights(
                    session,
                    user_id=weight_loss_user_id,
                    objective="lose_fat",
                    target_weight=65.0,
                    calories=1900,
                    protein=140,
                    carbs=180,
                    fats=65,
                    weights=[
                        (today - timedelta(days=28), 70.0),
                        (today - timedelta(days=21), 70.5),
                        (today - timedelta(days=14), 71.0),
                        (today - timedelta(days=7), 71.5),
                        (today, 72.0),
                    ],
                    today=today,
                )
                await _seed_meals(
                    session,
                    user_id=weight_loss_user_id,
                    meals=WEIGHT_LOSS_MEALS,
                    food_ids=food_ids,
                    start=start,
                    today=today,
                )

            if muscle_gain_user_id is not None:
                await _seed_goals_and_weights(
                    session,
                    user_id=muscle_gain_user_id,
                    objective="build_muscle",
                    target_weight=75.0,
                    calories=2700,
                    protein=160,
                    carbs=350,
                    fats=75,
                    weights=[
                        (today - timedelta(days=28), 70.0),
                        (today - timedelta(days=21), 69.7),
                        (today - timedelta(days=14), 69.4),
                        (today - timedelta(days=7), 69.1),
                        (today, 68.8),
                    ],
                    today=today,
                )
                await _seed_meals(
                    session,
                    user_id=muscle_gain_user_id,
                    meals=MUSCLE_GAIN_MEALS,
                    food_ids=food_ids,
                    start=start,
                    today=today,
                )
                await _seed_muscle_gain_workouts(
                    session,
                    user_id=muscle_gain_user_id,
                    ex_ids=ex_ids,
                    start=start,
                    today=today,
                )
    finally:
        await engine.dispose()

    seeded_parts = []
    if weight_loss_user_id is not None:
        seeded_parts.append(f"weight_loss -> user {weight_loss_user_id}")
    if muscle_gain_user_id is not None:
        seeded_parts.append(f"muscle_gain -> user {muscle_gain_user_id}")
    print(f"[PRODUCTION DEMO] Seeded AI-trainer demo data ({', '.join(seeded_parts)}).")


if __name__ == "__main__":
    cli_args = _parse_args()
    asyncio.run(
        seed(
            weight_loss_user_id=cli_args.weight_loss_user_id,
            muscle_gain_user_id=cli_args.muscle_gain_user_id,
            database_url=cli_args.database_url,
            dry_run=cli_args.dry_run,
        )
    )
