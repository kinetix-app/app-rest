"""Seed idempotent AI-trainer POC demo data for local accounts 1 and 2."""

import asyncio
from datetime import UTC, date, datetime, time, timedelta

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import Settings

USER1_MEALS: dict[str, list[tuple[str, float]]] = {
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

USER2_MEALS: dict[str, list[tuple[str, float]]] = {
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
        raise SystemExit(f"Missing catalog foods ({', '.join(missing)}). Run `make migrate` first.")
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


async def _seed_user2_workouts(session: AsyncSession, *, start: date, today: date) -> None:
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
            "Run `make seed-exercises DATASET=../exercises` first."
        )
    start_dt = datetime.combine(start, time.min, UTC)
    await session.execute(
        sa.text(
            "DELETE FROM exercise_set WHERE session_exercise_id IN ("
            "SELECT se.id FROM session_exercise se "
            "JOIN training_session ts ON ts.id = se.session_id "
            "WHERE ts.user_id = 2 AND ts.started_at >= :start_dt)"
        ),
        {"start_dt": start_dt},
    )
    await session.execute(
        sa.text(
            "DELETE FROM session_exercise WHERE session_id IN ("
            "SELECT id FROM training_session WHERE user_id = 2 AND started_at >= :start_dt)"
        ),
        {"start_dt": start_dt},
    )
    await session.execute(
        sa.text("DELETE FROM training_session WHERE user_id = 2 AND started_at >= :start_dt"),
        {"start_dt": start_dt},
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
                "VALUES (2, 'gym', :s, :e, 'Short gym session') RETURNING id"
            ),
            {"s": started, "e": ended},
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


async def seed() -> None:
    settings = Settings()
    engine = create_async_engine(settings.database_connection_url(), pool_pre_ping=True)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    today = datetime.now(UTC).date()
    start = today - timedelta(days=29)
    try:
        async with sessions() as session, session.begin():
            existing_users = set(
                await session.scalars(sa.text("SELECT id FROM users WHERE id IN (1, 2)"))
            )
            if existing_users != {1, 2}:
                raise SystemExit("Users 1 and 2 must exist before running this seed script.")

            food_names = {
                name
                for meals in (USER1_MEALS, USER2_MEALS)
                for items in meals.values()
                for name, _ in items
            }
            food_ids = await _food_ids_by_name(session, food_names)

            await _seed_goals_and_weights(
                session,
                user_id=1,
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
                session, user_id=1, meals=USER1_MEALS, food_ids=food_ids, start=start, today=today
            )

            await _seed_goals_and_weights(
                session,
                user_id=2,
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
                session, user_id=2, meals=USER2_MEALS, food_ids=food_ids, start=start, today=today
            )
            await _seed_user2_workouts(session, start=start, today=today)
    finally:
        await engine.dispose()
    print("Seeded AI-trainer POC demo data for users 1 and 2.")


if __name__ == "__main__":
    asyncio.run(seed())
