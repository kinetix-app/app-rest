"""Alembic environment sharing the application's typed connection settings."""

import asyncio

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import DatabaseSettings
from app.db.base import Base
from app.features.accounts import models  # noqa: F401
from app.features.goals import models as goal_models  # noqa: F401
from app.features.jams import models as jam_models  # noqa: F401
from app.features.leagues import models as league_models  # noqa: F401
from app.features.leagues import (
    penalties,  # noqa: F401
    result_models,  # noqa: F401
)
from app.features.notifications import models as notification_models  # noqa: F401
from app.features.notifications.inbox import Notification  # noqa: F401
from app.features.nutrition import models as nutrition_models  # noqa: F401
from app.features.posts import models as post_models  # noqa: F401
from app.features.social import models as social_models  # noqa: F401
from app.features.subscriptions import models as subscription_models  # noqa: F401
from app.features.trainer.router import Analysis  # noqa: F401
from app.features.training import models as training_models  # noqa: F401

# Import implemented feature models here so autogenerate sees their tables.
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(
        url=DatabaseSettings().database_connection_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    settings = DatabaseSettings()
    engine = create_async_engine(
        settings.database_connection_url(),
        poolclass=pool.NullPool,
        connect_args=settings.database_connect_args(),
    )
    try:
        async with engine.connect() as connection:
            await connection.run_sync(do_run_migrations)
    finally:
        await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
elif connection := context.config.attributes.get("connection"):
    do_run_migrations(connection)
else:
    asyncio.run(run_migrations_online())
