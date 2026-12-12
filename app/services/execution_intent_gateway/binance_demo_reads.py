"""hk 8793 — the SELECT-only and demo-account reads of the Binance demo issuer.

Database reads open their own short transactions and never write. Broker reads go
through the hk 8701 execution client (``demo-api.binance.com`` only; it fails closed on
the env switch, credentials and host allowlist) and never place or cancel anything.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.execution_intent import BINANCE_DEMO_ACCOUNT
from app.services.execution_intent_gateway.binance_demo_forwarder import (
    default_client,
)
from app.services.execution_intent_gateway.binance_demo_issuer import (
    Holding,
    SymbolFilters,
)
from app.services.execution_intent_gateway.binance_demo_store import (
    _EXECUTOR_OWNS_PLAN,
    _PRIOR_UNSETTLED,
    AUTHORIZED_STAGES,
    PLAN_MARKET,
    BinanceDemoStore,
)
from app.services.execution_intent_gateway.decisions import IntentSnapshot
from app.services.execution_intent_gateway.live_authority import SqlStrategyReader

#: Unsent room of every other unexpired buy intent: what it may still spend.
_RESERVED = text(
    """
    SELECT COALESCE(SUM(GREATEST(
               i.max_notional_krw - COALESCE(s.sent, 0), 0)), 0)
      FROM review.execution_intents i
      LEFT JOIN LATERAL (
          SELECT SUM(CEIL(c.quantity_decimal * c.limit_price_krw)) AS sent
            FROM review.execution_child_requests c
           WHERE c.intent_id = i.id AND c.state NOT IN ('refused', 'not_sent')
      ) s ON TRUE
     WHERE i.account = 'binance_spot_demo' AND i.side = 'buy'
       AND i.expires_at > :now AND i.id <> :exclude
    """
)

#: The fills this account has proven from its own orders: the ledger row of an
#: accepted or uncertain child, booked by order lookup plus ``myTrades`` (hk 8701).
_PROVEN_FILLS = text(
    """
    SELECT l.side,
           COALESCE(SUM(CAST(l.metadata ->> 'filled_qty' AS numeric)), 0)
      FROM review.execution_child_requests c
      JOIN review.execution_intents i ON i.id = c.intent_id
      JOIN public.binance_demo_order_ledger l
        ON l.client_order_id = c.result ->> 'client_order_id'
     WHERE i.account = 'binance_spot_demo' AND i.symbol = :symbol
       AND c.action = 'submit' AND c.state IN ('accepted', 'uncertain')
       AND l.lifecycle_state IN ('filled', 'closed', 'reconciled')
       AND l.metadata ->> 'filled_qty' IS NOT NULL
     GROUP BY l.side
    """
)


class SqlBinanceDemoReads:
    def __init__(
        self,
        session_factory: Callable[[], AsyncSession],
        *,
        client_factory: Callable[[], Any] = default_client,
    ) -> None:
        self._session_factory = session_factory
        self._client_factory = client_factory
        self._store = BinanceDemoStore(session_factory)

    async def account_ref(self) -> str | None:
        try:
            client = self._client_factory()
        except Exception:  # noqa: BLE001 - an unreadable account is unassigned
            return None
        try:
            return f"{BINANCE_DEMO_ACCOUNT}:{client.credential_fingerprint}"
        finally:
            await client.aclose()

    async def filters(self, symbol: str) -> SymbolFilters:
        from app.services.brokers.binance.spot_demo.mcp_orders import (
            parse_symbol_rules,
        )

        client = self._client_factory()
        try:
            rules = parse_symbol_rules(await client.get_symbol_info(symbol=symbol))
        finally:
            await client.aclose()
        return SymbolFilters(
            base_asset=rules.base_asset,
            quote_asset=rules.quote_asset,
            step_size=rules.step_size,
            min_qty=rules.min_qty,
            tick_size=rules.tick_size,
            min_price=rules.min_price,
            min_notional=rules.min_notional,
        )

    async def holding(self, asset: str) -> Holding:
        client = self._client_factory()
        try:
            balance = await client.get_asset_balance(asset=asset)
        finally:
            await client.aclose()
        return Holding(free=balance.free, locked=balance.locked)

    async def strategy_authorized(self, strategy: str) -> bool:
        async with self._session_factory() as session:
            try:
                stage = await SqlStrategyReader(session).current(strategy)
            finally:
                await session.rollback()
        return (
            stage is not None
            and stage.strategy_id == strategy
            and stage.stage in AUTHORIZED_STAGES
            and PLAN_MARKET in stage.markets
        )

    async def prior_unsettled(self, symbol: str, *, exclude: UUID) -> bool:
        async with self._session_factory() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            found = await session.scalar(
                _PRIOR_UNSETTLED, {"symbol": symbol, "intent_id": exclude}
            )
            await session.rollback()
        return bool(found)

    async def executor_owns_plan(self, symbol: str, plan_version: int) -> bool:
        async with self._session_factory() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            found = await session.scalar(
                _EXECUTOR_OWNS_PLAN, {"symbol": symbol, "version": plan_version}
            )
            await session.rollback()
        return bool(found)

    async def reserved_notional_e8(self, *, now: datetime, exclude: UUID) -> int:
        async with self._session_factory() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            value = await session.scalar(_RESERVED, {"now": now, "exclude": exclude})
            await session.rollback()
        return int(value or 0)

    async def proven_net_quantity(self, symbol: str) -> Decimal:
        async with self._session_factory() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            result = await session.execute(_PROVEN_FILLS, {"symbol": symbol})
            rows = {str(side): Decimal(str(total)) for side, total in result}
            await session.rollback()
        return max(
            rows.get("BUY", Decimal(0)) - rows.get("SELL", Decimal(0)), Decimal(0)
        )

    async def intent(self, intent_id: UUID) -> IntentSnapshot | None:
        return await self._store.read_intent(intent_id)
