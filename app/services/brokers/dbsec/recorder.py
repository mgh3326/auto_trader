"""Append DB Securities observations to the research schema."""

from __future__ import annotations

from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from .market_data import Observation

DAY_TABLE = "dbsec_mini_futures_day_quotes"
NIGHT_TABLE = "dbsec_mini_futures_night_events"

_DAY_INSERT = sa.text(
    f"""INSERT INTO research.{DAY_TABLE}
    (api_id, symbol, provider_date, provider_time, first_received_at, market_data)
    VALUES (:api_id, :symbol, :provider_date, :provider_time, :first_received_at, :market_data)"""
).bindparams(sa.bindparam("market_data", type_=JSONB))
_NIGHT_INSERT = sa.text(
    f"""INSERT INTO research.{NIGHT_TABLE}
    (api_id, symbol, provider_date, provider_time, first_received_at, market_data)
    VALUES (:api_id, :symbol, :provider_date, :provider_time, :first_received_at, :market_data)"""
).bindparams(sa.bindparam("market_data", type_=JSONB))


async def append_observation(session: AsyncSession, observation: Observation) -> None:
    statement = _DAY_INSERT if observation.api_id == "FOPRICE" else _NIGHT_INSERT
    await session.execute(
        statement,
        {
            "api_id": observation.api_id,
            "symbol": observation.symbol,
            "provider_date": observation.provider_date,
            "provider_time": observation.provider_time,
            "first_received_at": observation.first_received_at,
            "market_data": observation.values,
        },
    )
