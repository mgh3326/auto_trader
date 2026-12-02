"""Append individual market observations, including failed broker reads."""

from datetime import UTC, datetime

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.timezone import today_kst
from app.services.account_value.readers import BrokerReader
from app.services.account_value.snapshot import Holding, Observation, serialize
from app.services.brokers.binance.usdm_position_snapshot import (
    client_from_env,
    load_confirmed,
)
from app.services.candidate_scoring.add_on_budget import FUNDING_KEY

_INSERT = text("""
    INSERT INTO review.candidate_scoring_holdings
        (broker, market, account, observed_at, holdings, cash, reasons)
    VALUES (:broker, :market, :account, :observed_at, :holdings, :cash, :reasons)
    RETURNING id
""").bindparams(
    bindparam("holdings", type_=JSONB),
    bindparam("cash", type_=JSONB),
    bindparam("reasons", type_=JSONB),
)


_PUBLISH = text("""
    INSERT INTO review.candidate_scoring_holdings_publications (snapshot_id)
    VALUES (:snapshot_id)
""")


async def _commit_observation(session: AsyncSession, row: dict) -> None:
    snapshot_id = (await session.execute(_INSERT, row)).scalar_one()
    await session.commit()
    # The publication clock is assigned by PostgreSQL after the observation
    # commit. A crash here leaves the observation excluded from scoring.
    await session.execute(_PUBLISH, {"snapshot_id": snapshot_id})
    await session.commit()


async def _capture_binance_usdm(
    session: AsyncSession, observed_at: datetime, *, commit: bool
) -> dict:
    from app.services.brokers.binance.usdm_position_snapshot import UsdmPositionsError

    account = "binance-usdm:binance_usdm:identity_unknown"
    client = None
    try:
        client, expected = client_from_env()
        account = f"binance-usdm:binance_usdm:{expected}"
        client_ref = client
        try:
            positions = await load_confirmed(client_ref, expected)
        finally:
            await client_ref.aclose()
        client = None
        observation = Observation(
            account,
            "binance",
            today_kst(),
            observed_at,
            tuple(
                Holding(position.symbol, position.size, "USDT", None, None, None)
                for position in positions
            ),
            {},
            (),
        )
        row = serialize(observation)
        for entry, position in zip(row["holdings"], positions, strict=True):
            entry["side"] = position.side
    except Exception as exc:
        if client is not None:
            try:
                await client.aclose()
            except Exception:
                pass
        if commit:
            await session.rollback()
            await _commit_observation(
                session,
                {
                    "broker": "binance-usdm",
                    "market": "binance",
                    "account": account,
                    "observed_at": observed_at,
                    "holdings": [],
                    "cash": {},
                    "reasons": ["holdings_read_failed"],
                },
            )
        if isinstance(exc, UsdmPositionsError):
            raise
        raise UsdmPositionsError("positions_invalid") from exc
    if commit:
        await _commit_observation(session, {**row, "broker": "binance-usdm"})
    return {
        "broker": "binance-usdm",
        "market": "binance",
        "observed_at": row["observed_at"].isoformat(),
        "position_count": len(row["holdings"]),
        "reasons": row["reasons"],
    }


async def capture_holdings(
    session: AsyncSession, broker: str, market: str, *, commit: bool
) -> dict:
    if broker == "binance-usdm" and market == "binance":
        return await _capture_binance_usdm(session, datetime.now(UTC), commit=commit)
    if broker not in {"kis", "toss", "upbit"} or (
        market not in ({"crypto"} if broker == "upbit" else {"kr", "us"})
    ):
        raise ValueError("unsupported broker/market")
    observed_at = datetime.now(UTC)
    reader = BrokerReader(session, broker, market)
    try:
        (observation,) = await reader.read(
            scoring=True, observed_at=observed_at, capture_funding=True
        )
        row = serialize(observation)
        if observation.scoring_funding is not None:
            row["cash"][FUNDING_KEY] = observation.scoring_funding
        if "account_identity_unknown" in row["reasons"]:
            raise ValueError("scoring holdings account identity unavailable")
    except Exception:
        if commit:
            await session.rollback()
            await _commit_observation(
                session,
                {
                    "broker": broker,
                    "market": market,
                    "account": reader.account,
                    "observed_at": observed_at,
                    "holdings": [],
                    "cash": {},
                    "reasons": ["holdings_read_failed"],
                },
            )
        raise
    if commit:
        await _commit_observation(session, {**row, "broker": broker})
    return {
        "broker": broker,
        "market": market,
        "observed_at": row["observed_at"].isoformat(),
        "position_count": len(row["holdings"]),
        "reasons": row["reasons"],
    }
