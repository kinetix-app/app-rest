"""League-local penalty pools with versions effective from round boundaries."""

from datetime import UTC, datetime
from typing import Annotated

import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.base import Base
from app.features.leagues.calendar import materialize_rounds
from app.features.leagues.errors import LegacyLeagueUnavailable
from app.features.leagues.service import require_league_admin
from app.features.leagues.standings import lock_league

league_penalty_pool = sa.Table(
    "league_penalty_pool",
    Base.metadata,
    sa.Column("league_id", sa.BigInteger, sa.ForeignKey("league.id"), primary_key=True),
    sa.Column("effective_at", sa.DateTime(timezone=True), primary_key=True),
    sa.Column("penalties", ARRAY(sa.Text), nullable=False),
)

Penalty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class PenaltyPoolUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    penalties: list[Penalty] = Field(max_length=20)

    @field_validator("penalties")
    @classmethod
    def unique_penalties(cls, penalties: list[str]) -> list[str]:
        if any("\x00" in item for item in penalties):
            raise ValueError("Penalties must be plain text")
        if len({item.casefold() for item in penalties}) != len(penalties):
            raise ValueError("Penalties must be distinct")
        return penalties


class PenaltyPoolView(BaseModel):
    active_penalties: list[str]
    configured_penalties: list[str]
    takes_effect_at: datetime | None


async def penalties_at(session: AsyncSession, league_id: int, starts_at: datetime) -> list[str]:
    return (
        await session.scalar(
            sa.select(league_penalty_pool.c.penalties)
            .where(
                league_penalty_pool.c.league_id == league_id,
                league_penalty_pool.c.effective_at <= starts_at,
            )
            .order_by(league_penalty_pool.c.effective_at.desc())
            .limit(1)
        )
        or []
    )


async def read_pool(session: AsyncSession, user_id: int, league_id: int) -> PenaltyPoolView:
    async with session.begin():
        league = await lock_league(session, user_id, league_id)
        current = await materialize_rounds(session, league, datetime.now(UTC))
        active = await penalties_at(session, league_id, current.start_at)
        configured = await penalties_at(session, league_id, current.end_at)
        return PenaltyPoolView(
            active_penalties=active,
            configured_penalties=configured,
            takes_effect_at=current.end_at if configured != active else None,
        )


async def save_pool(
    session: AsyncSession, user_id: int, league_id: int, penalties: list[str]
) -> PenaltyPoolView:
    async with session.begin():
        league = await require_league_admin(session, user_id, league_id, lock=True)
        if league.timezone is None:
            raise LegacyLeagueUnavailable
        current = await materialize_rounds(session, league, datetime.now(UTC))
        active = await penalties_at(session, league_id, current.start_at)
        if penalties == active:
            await session.execute(
                league_penalty_pool.delete().where(
                    league_penalty_pool.c.league_id == league_id,
                    league_penalty_pool.c.effective_at == current.end_at,
                )
            )
        else:
            await session.execute(
                insert(league_penalty_pool)
                .values(league_id=league_id, effective_at=current.end_at, penalties=penalties)
                .on_conflict_do_update(
                    index_elements=["league_id", "effective_at"], set_={"penalties": penalties}
                )
            )
        return PenaltyPoolView(
            active_penalties=active,
            configured_penalties=penalties,
            takes_effect_at=current.end_at if penalties != active else None,
        )
