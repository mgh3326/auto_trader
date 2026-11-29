"""Append-only mock signal attribution and exact journal projection."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.mock_strategy import MockStrategyOrder

BATCH_PRODUCTS = {
    "alpaca_paper": "us_equity",
    "alpaca_paper_crypto": "crypto",
    "binance_spot_demo": "crypto",
    "binance_futures_demo": "crypto",
}


@dataclass(frozen=True)
class Signal:
    signal_id: UUID
    product: str
    session_name: str
    symbol: str
    side: str
    strategy: str
    reference_price: Decimal
    observed_at: datetime


async def get_signal(session: AsyncSession, signal_id: UUID) -> Signal:
    result = await session.execute(
        text("SELECT * FROM review.mock_fanout_signals WHERE signal_id = :signal_id"),
        {"signal_id": signal_id},
    )
    row = result.mappings().one_or_none()
    if row is None:
        raise ValueError("unknown signal_id")
    return Signal(**row)


async def record_signal(session: AsyncSession, signal: Signal) -> None:
    if signal.observed_at.utcoffset() is None:
        raise ValueError("observed_at must include a timezone")
    await session.execute(
        text("""
        INSERT INTO review.mock_fanout_signals
            (signal_id, product, session_name, symbol, side, strategy, reference_price, observed_at)
        VALUES
            (:signal_id, :product, :session_name, :symbol, :side, :strategy,
             :reference_price, :observed_at)
        ON CONFLICT (signal_id) DO NOTHING
        """),
        vars(signal),
    )
    if await get_signal(session, signal.signal_id) != signal:
        raise ValueError("signal_id already identifies different terms")


async def bind_batch_order(
    session: AsyncSession,
    signal_id: UUID,
    route: str,
    account_ref: str,
    client_order_id: str,
) -> None:
    """Bind the immutable client order key of an existing batch entry."""
    signal = await get_signal(session, signal_id)
    if BATCH_PRODUCTS.get(route) != signal.product:
        raise ValueError("route does not support the signal product")
    order = await session.scalar(
        select(MockStrategyOrder).where(
            MockStrategyOrder.venue == route,
            MockStrategyOrder.account_ref == account_ref,
            MockStrategyOrder.client_order_id == client_order_id,
            MockStrategyOrder.symbol == signal.symbol,
            MockStrategyOrder.side == signal.side,
            MockStrategyOrder.strategy_id == signal.strategy,
        )
    )
    if order is None or signal.side not in {"buy", "short"}:
        raise ValueError("no matching batch entry")
    params = {
        "signal_id": signal_id,
        "route": route,
        "account_ref": account_ref,
        "native_key": client_order_id,
    }
    await session.execute(
        text("""
        INSERT INTO review.mock_fanout_events
            (signal_id, route, account_ref, phase, state, native_key)
        VALUES (:signal_id, :route, :account_ref, 'shadow', 'batch_runner_only', :native_key)
        ON CONFLICT (signal_id, route, account_ref, phase) DO NOTHING
        """),
        params,
    )
    binding = await session.scalar(
        text("""
        SELECT native_key FROM review.mock_fanout_events
        WHERE signal_id = :signal_id AND route = :route AND account_ref = :account_ref
          AND phase = 'shadow'
        """),
        params,
    )
    if binding != client_order_id:
        raise ValueError("account already has a different shadow binding")


async def project_signal(session: AsyncSession, signal_id: UUID) -> dict:
    signal = await get_signal(session, signal_id)
    rows = await session.execute(
        text("""
        SELECT e.route, e.account_ref, e.phase, e.state, e.native_key,
               COALESCE(j.status, kw.status, kis.status, nh.state) AS journal_status,
               COALESCE(j.entry_price, kw.avg_fill_price, nh.avg_fill_price) AS fill_price,
               j.exit_price,
               CASE
                 WHEN e.state = 'rejected' THEN 'native_rejected'
                 WHEN e.state = 'not_submitted' THEN 'native_not_submitted'
                 WHEN e.phase = 'shadow' THEN e.state
               END AS reason_code,
               COALESCE(kw.lifecycle_state, kis.lifecycle_state, nh.reconcile_state)
                    AS reconcile_state
        FROM review.mock_fanout_events AS e
        LEFT JOIN review.mock_strategy_orders AS j
          ON j.venue = e.route AND j.account_ref = e.account_ref
         AND j.client_order_id = e.native_key
        LEFT JOIN review.kiwoom_mock_order_ledger AS kw
          ON e.route IN ('kiwoom_mock_kr', 'kiwoom_mock_us') AND kw.id::text = e.native_key
        LEFT JOIN review.kis_mock_order_ledger AS kis
          ON e.route = 'kis_mock' AND kis.id::text = e.native_key
        LEFT JOIN review.nhplug_mock_order_ledger AS nh
          ON e.route = 'nh_mock' AND nh.id::text = e.native_key
        WHERE e.signal_id = :signal_id
        ORDER BY e.route, e.account_ref, e.recorded_at, e.phase
        """),
        {"signal_id": signal_id},
    )
    accounts: dict[tuple[str, str], dict] = {}
    for row in rows.mappings():
        account = accounts.setdefault(
            (row.route, row.account_ref),
            {"route": row.route, "account_ref": row.account_ref, "events": []},
        )
        account["events"].append(dict(row))
        if row.fill_price is not None:
            account["fill_price_delta"] = row.fill_price - signal.reference_price
    return {**vars(signal), "accounts": list(accounts.values())}


async def append_event(
    session: AsyncSession,
    signal_id: UUID,
    route: str,
    account_ref: str,
    phase: str,
    state: str,
    native_key: str | None = None,
) -> bool:
    """Claim a configured native route or append its first dispatch result."""
    result = await session.scalar(
        text("""
        INSERT INTO review.mock_fanout_events
            (signal_id, route, account_ref, phase, state, native_key)
        VALUES (:signal_id, :route, :account_ref, :phase, :state, :native_key)
        ON CONFLICT DO NOTHING
        RETURNING true
        """),
        {
            "signal_id": signal_id,
            "route": route,
            "account_ref": account_ref,
            "phase": phase,
            "state": state,
            "native_key": native_key,
        },
    )
    return result is True
