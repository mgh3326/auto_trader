"""Link USD-M fill order IDs to P4 claim keys using terminal journal evidence."""

from dataclasses import dataclass, replace

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.services.brokers.binance.usdm_live_pilot.config import P4_EVENTS_TABLE
from app.services.brokers.binance.usdm_live_pilot.signing import ReadinessError

from .types import Fill


@dataclass(frozen=True)
class PilotOrders:
    by_order_id: dict[int, str]
    has_unresolved: bool


async def load_pilot_orders(
    sessions: async_sessionmaker[AsyncSession], fingerprint: str, symbol: str
) -> PilotOrders | None:
    try:
        async with sessions() as session:
            return await read_pilot_orders(session, fingerprint, symbol)
    except (SQLAlchemyError, OSError):
        return None


async def read_pilot_orders(
    session: AsyncSession, fingerprint: str, symbol: str
) -> PilotOrders:
    rows = await session.execute(
        text(f"""
            SELECT claim.details ->> 'key' AS key, outcome.details AS outcome
            FROM {P4_EVENTS_TABLE} AS claim
            LEFT JOIN {P4_EVENTS_TABLE} AS outcome
              ON outcome.fingerprint = claim.fingerprint
             AND outcome.event_key = 'outcome:' || (claim.details ->> 'key')
             AND outcome.kind = 'outcome'
            WHERE claim.fingerprint = :fingerprint AND claim.kind = 'claim'
              AND claim.details ->> 'symbol' = :symbol
              AND claim.event_key = 'claim:' || (claim.details ->> 'key')
        """),
        {"fingerprint": fingerprint, "symbol": symbol},
    )
    index: dict[int, str] = {}
    unresolved = False
    for key, outcome in rows:
        if outcome is None:
            unresolved = True
        elif type(outcome.get("order_id")) is int:
            index[outcome["order_id"]] = key
    return PilotOrders(index, unresolved)


def attribute(fill: Fill, pilot: PilotOrders | None) -> Fill:
    if fill.product == "spot":
        return replace(fill, origin="manual")
    if pilot is None:
        raise ReadinessError("p4_journal_unavailable")
    if key := pilot.by_order_id.get(fill.order_id):
        return replace(fill, origin="p4", client_order_id=key)
    # The journal clock cannot bound the Binance matching-engine timestamp.
    if pilot.has_unresolved:
        raise ReadinessError("p4_claim_unresolved")
    return replace(fill, origin="manual")
