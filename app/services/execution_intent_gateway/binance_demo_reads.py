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
from app.services.execution_intent_gateway.binance_demo_ids import (
    client_order_id_sql,
)
from app.services.execution_intent_gateway.binance_demo_issuer import (
    Holding,
    SymbolFilters,
)
from app.services.execution_intent_gateway.binance_demo_store import (
    _PRIOR_UNSETTLED,
    BinanceDemoStore,
    executor_owns_plan,
    plan_is_current,
    proven_remaining,
    strategy_authorized,
    symbol_has_manual_root,
)
from app.services.execution_intent_gateway.decisions import IntentSnapshot

#: What every other buy intent of the account still holds of the demo's free USDT:
#: the unsent room of an unexpired one, plus every order in flight (a child whose
#: hk 8701 ledger row is not settled) until the ledger settles it -- a ``sending``
#: child is not yet reflected in the broker balance, so it is never credited as spent.
_RESERVED = text(
    f"""
    SELECT COALESCE(SUM(
               CASE WHEN i.expires_at > :now
                    THEN GREATEST(i.max_notional_krw - COALESCE(s.sent, 0), 0)
                    ELSE 0 END
               + COALESCE(s.inflight, 0)), 0)
      FROM review.execution_intents i
      LEFT JOIN LATERAL (
          SELECT SUM(x.n) AS sent,
                 SUM(CASE WHEN x.settled THEN 0 ELSE x.n END) AS inflight
            FROM (
                SELECT CEIL(c.quantity_decimal * c.limit_price_krw) AS n,
                       (l.lifecycle_state IN ('filled', 'closed', 'cancelled',
                                              'reconciled')) AS settled
                  FROM review.execution_child_requests c
                  LEFT JOIN public.binance_demo_order_ledger l
                    ON l.client_order_id = {client_order_id_sql("c")}
                 WHERE c.intent_id = i.id AND c.state NOT IN ('refused', 'not_sent')
            ) x
      ) s ON TRUE
     WHERE i.account = 'binance_spot_demo' AND i.side = 'buy'
       AND i.id <> :exclude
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
                return await strategy_authorized(session, strategy)
            finally:
                await session.rollback()

    async def symbol_has_manual_root(self, symbol: str) -> bool:
        async with self._session_factory() as session:
            return await symbol_has_manual_root(session, symbol)

    async def plan_is_current(self, symbol: str, plan_version: int, side: str) -> bool:
        async with self._session_factory() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            try:
                return await plan_is_current(session, symbol, plan_version, side)
            finally:
                await session.rollback()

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
            found = await executor_owns_plan(
                session, symbol=symbol, plan_version=plan_version
            )
            await session.rollback()
        return found

    async def reserved_notional_e8(self, *, now: datetime, exclude: UUID) -> int:
        async with self._session_factory() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            value = await session.scalar(_RESERVED, {"now": now, "exclude": exclude})
            await session.rollback()
        return int(value or 0)

    async def proven_net_quantity(self, symbol: str, account_ref: str) -> Decimal:
        async with self._session_factory() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            try:
                return await proven_remaining(
                    session, symbol=symbol, account_ref=account_ref
                )
            finally:
                await session.rollback()

    async def intent(self, intent_id: UUID) -> IntentSnapshot | None:
        return await self._store.read_intent(intent_id)
