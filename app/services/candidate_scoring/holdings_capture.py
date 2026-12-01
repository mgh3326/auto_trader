"""Append individual market observations, including failed broker reads."""

from datetime import UTC, datetime

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.account_value.readers import BrokerReader
from app.services.account_value.snapshot import serialize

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


async def capture_holdings(
    session: AsyncSession, broker: str, market: str, *, commit: bool
) -> dict:
    if broker not in {"kis", "toss", "upbit"} or (
        market not in ({"crypto"} if broker == "upbit" else {"kr", "us"})
    ):
        raise ValueError("unsupported broker/market")
    observed_at = datetime.now(UTC)
    reader = BrokerReader(session, broker, market)
    try:
        (observation,) = await reader.read(scoring=True, observed_at=observed_at)
        row = serialize(observation)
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
