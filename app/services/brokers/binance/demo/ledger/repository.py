"""ROB-298 — Internal repository for BinanceDemoOrderLedger.

Service-internal. Never import this from outside
``app/services/brokers/binance/demo/ledger/``. The AST guard in
``tests/services/brokers/binance/demo/test_ledger_service.py``
will fail if you do.
"""

from __future__ import annotations

import datetime as dt
import hashlib
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, bindparam, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.binance_demo_ids import (
    client_order_id_sql,
    credential_fingerprint,
)
from app.core.binance_demo_lifecycle import OwnedPosition
from app.models.binance_demo_order_ledger import (
    BLOCKING_ROOT_LIFECYCLE_STATES,
    BinanceDemoOrderLedger,
)
from app.models.crypto_instruments import CryptoInstrument
from app.services.brokers.binance.demo.errors import (
    BinanceDemoDuplicateAcknowledgement,
)

# Lifecycle states that block starting a new lifecycle for a symbol: a
# row is either in flight (planned..filled) or in an unresolved anomaly.
# closed / reconciled / cancelled free the slot (cooldown then spaces
# re-entry). Single source of truth for read-side "is this open?" — shared
# with the model's partial-unique index predicate (ROB-844).
OPEN_LIFECYCLE_STATES: tuple[str, ...] = BLOCKING_ROOT_LIFECYCLE_STATES
ROUNDTRIP_TAG = "hk7405-demo-roundtrip"
# hk 8707 — the spot demo MCP surface (hk 8701) owns its own open-root cap,
# mirroring the hk 7405 round-trip precedent: its roots count only against its
# own cap and never against the legacy (TREND / smoke / scalping) cap.
MCP_SPOT_TAG = "hk8701-binance-demo-mcp"
ROOT_SCOPE_LEGACY = "legacy"
ROOT_SCOPE_ROUNDTRIP = "roundtrip"
ROOT_SCOPE_MCP_SPOT = "mcp_spot"

# ROB-844 — stable, process-wide 64-bit key for the transaction-scoped advisory
# lock that serializes root-entry reservations across the single configured Demo
# account scope (TaskIQ / MCP / websocket are distinct processes on one DB, so an
# in-memory guard cannot serialize them — a Postgres advisory lock can). Derived
# deterministically from a namespace string so every process computes the same
# key without a migration or shared constant table.
_ROOT_RESERVATION_LOCK_KEY: int = int.from_bytes(
    hashlib.sha256(b"binance_demo_order_ledger:root_reservation").digest()[:8],
    "big",
    signed=True,
)

# Normalized, stable reservation outcomes (never leak IntegrityError upward).
RESERVATION_RESERVED = "reserved"
RESERVATION_EXPOSURE_SLOT_TAKEN = "exposure_slot_taken"
RESERVATION_REPLAYED = "replayed"
RESERVATION_IDEMPOTENCY_IN_PROGRESS = "idempotency_in_progress"
RESERVATION_IDEMPOTENCY_COLLISION = "idempotency_collision"

_IDEMPOTENCY_TERMINAL_STATES = frozenset(
    {
        "cancelled",
        "reconciled",
        "anomaly",
    }
)
_PAPER_EXECUTION_IDENTITY_KEY = "paper_execution_identity"

_E1_ENTRY_EXPOSURE = text(
    f"""
    SELECT EXISTS (
        SELECT 1 FROM public.binance_demo_order_ledger l
          JOIN public.crypto_instruments k ON k.id = l.instrument_id
         WHERE k.venue = 'binance' AND k.product = 'spot' AND k.venue_symbol = :symbol
           AND l.product = 'spot' AND l.venue_host = 'demo-api.binance.com'
           AND l.side = 'BUY' AND l.parent_client_order_id IS NULL
           AND l.lifecycle_state IN :open_states
           AND l.metadata ->> 'source' = 'hk8701-binance-demo-mcp'
           AND (l.metadata ->> 'operation_owner' = 'e1' OR l.metadata -> 'e1_claim' = 'true'::jsonb)
    ) OR EXISTS (
        SELECT 1 FROM review.execution_child_requests c
          JOIN review.execution_intents i ON i.id = c.intent_id
          LEFT JOIN public.binance_demo_order_ledger l
            ON l.client_order_id = {client_order_id_sql("c")}
           AND l.product = 'spot' AND l.venue_host = 'demo-api.binance.com'
           AND l.side = 'BUY' AND l.parent_client_order_id IS NULL
           AND l.metadata ->> 'source' = 'hk8701-binance-demo-mcp'
           AND l.metadata ->> 'operation_owner' = 'e1'
           AND l.metadata ->> 'credential_fingerprint'
               = substr(i.plan_account_ref, length('binance_spot_demo:') + 1)
           AND l.metadata ->> 'execution_intent_id' = CAST(i.id AS text)
           AND l.metadata ->> 'execution_child_id' = CAST(c.id AS text)
           AND l.metadata ->> 'execution_child_key' = c.idempotency_key
           AND EXISTS (
                SELECT 1 FROM public.crypto_instruments k
                 WHERE k.id = l.instrument_id AND k.venue = 'binance'
                   AND k.product = 'spot' AND k.venue_symbol = i.symbol
           )
         WHERE i.account = 'binance_spot_demo' AND i.symbol = :symbol
           AND i.side = 'buy' AND c.action = 'submit'
           AND (
                c.state = 'sending'
                OR (c.state IN ('uncertain', 'accepted') AND NOT COALESCE((
                    (l.lifecycle_state = 'cancelled' AND (
                        l.metadata ->> 'send_state' IN ('rejected', 'rejected_pre_send', 'absent_at_broker')
                        OR (l.broker_order_id IS NOT NULL
                            AND l.metadata -> 'cancel_evidence' ->> 'executed_qty' = '0')
                    ))
                    OR (l.lifecycle_state IN ('filled', 'closed', 'reconciled')
                        AND l.broker_order_id IS NOT NULL
                        AND l.metadata -> 'fill_evidence' ->> 'source'
                            IN ('order_query+myTrades', 'cancel_receipt+myTrades'))
                ), false))
           )
    )
    """
).bindparams(bindparam("open_states", expanding=True))


@dataclass(frozen=True)
class RootReservationResult:
    """Outcome of an atomic root-entry reservation (ROB-844).

    ``status`` is one of ``reserved`` / ``replayed`` /
    ``idempotency_in_progress`` / ``idempotency_collision`` /
    ``exposure_slot_taken``. ``row`` is the inserted or existing root when the
    outcome has native evidence. ``reason`` narrows a blocked outcome.
    """

    status: str
    row: BinanceDemoOrderLedger | None = None
    reason: str | None = None


_E1_POSITION = text(
    f"""
    WITH children AS (
        SELECT c.quantity_decimal, i.side,
               NULLIF(split_part(i.authorization_ref, :root_marker, 2), '') AS bound_root,
               l.id AS ledger_id, l.client_order_id, l.parent_client_order_id,
               l.lifecycle_state, l.broker_order_id, l.metadata, l.instrument_id,
               l.metadata -> 'fill_evidence' ->> 'source'
                   IN ('order_query+myTrades', 'cancel_receipt+myTrades') AS verified_fill,
               p.sell_target_price AS exit_price_ceiling, p.id AS exit_plan_id
          FROM review.execution_child_requests c
          JOIN review.execution_intents i ON i.id = c.intent_id
          LEFT JOIN public.level_plans p
            ON i.side = 'buy' AND p.id = i.level_plan_id AND p.batch_id = i.level_plan_batch_id
           AND p.plan_version = i.plan_version AND p.market = 'binance'
           AND p.symbol = i.symbol AND p.side = 'buy' AND p.state = 'active'
           AND p.venue = i.plan_venue AND p.session = i.plan_session
           AND p.created_at <= i.created_at
           AND p.mock_only AND p.account_type = 'demo' AND p.quote_currency = 'USDT'
           AND p.stop_price > 0 AND p.sell_target_price > p.stop_price
          LEFT JOIN public.binance_demo_order_ledger l
            ON l.client_order_id = {client_order_id_sql("c")}
           AND l.metadata ->> 'source' = 'hk8701-binance-demo-mcp'
           AND (
                (l.metadata ->> 'operation_owner' = 'e1'
                 AND l.metadata ->> 'execution_intent_id' = CAST(i.id AS text)
                 AND l.metadata ->> 'execution_child_id' = CAST(c.id AS text)
                 AND l.metadata ->> 'execution_child_key' = c.idempotency_key)
                OR l.metadata -> 'e1_claim' = 'true'::jsonb
           )
           AND l.metadata ->> 'credential_fingerprint' = :fingerprint
           AND l.product = 'spot' AND l.venue_host = 'demo-api.binance.com'
           AND l.side = upper(i.side)
           AND EXISTS (SELECT FROM public.crypto_instruments k WHERE k.id = l.instrument_id
                       AND k.venue = 'binance' AND k.product = 'spot' AND k.venue_symbol = :symbol)
         WHERE i.account = 'binance_spot_demo' AND i.symbol = :symbol
           AND i.plan_account_ref = :account_ref AND c.action = 'submit'
           AND c.state IN ('sending', 'uncertain', 'accepted')
           AND c.idempotency_key <> :exclude_key
    ), roots AS (
        SELECT client_order_id, CAST(metadata ->> 'base_net_quantity' AS numeric) AS acquired,
               exit_price_ceiling, exit_plan_id
          FROM children
         WHERE side = 'buy' AND parent_client_order_id IS NULL
           AND lifecycle_state = 'filled' AND broker_order_id IS NOT NULL
           AND verified_fill
           AND (CAST(:root_id AS text) IS NULL OR client_order_id = CAST(:root_id AS text))
    ), debits AS (
        SELECT r.client_order_id, c.quantity_decimal,
               CASE
                   WHEN c.lifecycle_state IN ('filled', 'closed', 'reconciled')
                    AND c.broker_order_id IS NOT NULL
                    AND c.verified_fill
                   THEN CAST(c.metadata ->> 'base_net_quantity' AS numeric)
                   WHEN c.lifecycle_state = 'cancelled'
                    AND (c.metadata ->> 'send_state' IN ('rejected', 'rejected_pre_send', 'absent_at_broker')
                         OR (c.broker_order_id IS NOT NULL
                             AND c.metadata -> 'cancel_evidence' ->> 'executed_qty' = '0'))
                   THEN 0
               END AS settled
          FROM roots r JOIN children c ON c.side = 'sell'
           AND (c.parent_client_order_id = r.client_order_id
                OR (c.ledger_id IS NULL AND (c.bound_root IS NULL OR c.bound_root = r.client_order_id)))
    )
    SELECT r.client_order_id AS root_id, r.acquired, r.exit_price_ceiling, r.exit_plan_id,
           COALESCE(SUM(d.settled), 0) AS settled,
           COALESCE(SUM(d.quantity_decimal) FILTER (WHERE d.settled IS NULL), 0) AS working,
           COALESCE(BOOL_OR(d.settled IS NULL) FILTER (WHERE d.client_order_id IS NOT NULL), false)
             AS unresolved
      FROM roots r LEFT JOIN debits d ON d.client_order_id = r.client_order_id
     GROUP BY r.client_order_id, r.acquired, r.exit_price_ceiling, r.exit_plan_id
    """
)


class BinanceDemoLedgerRepository:
    """Direct DB surface for the demo order ledger. Service-internal."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def insert_planned(
        self,
        *,
        instrument_id: int,
        product: str,
        venue_host: str,
        client_order_id: str,
        side: str,
        order_type: str,
        qty: Decimal,
        price: Decimal | None,
        tp_price: Decimal | None = None,
        sl_price: Decimal | None = None,
        parent_client_order_id: str | None = None,
        notional_usdt: Decimal | None = None,
        notional_override_reason: str | None = None,
        extra_metadata: dict[str, Any] | None = None,
        now: dt.datetime,
    ) -> BinanceDemoOrderLedger:
        """Insert a new ledger row in the ``planned`` lifecycle state."""
        row = BinanceDemoOrderLedger(
            instrument_id=instrument_id,
            product=product,
            venue_host=venue_host,
            client_order_id=client_order_id,
            parent_client_order_id=parent_client_order_id,
            side=side,
            order_type=order_type,
            qty=qty,
            price=price,
            tp_price=tp_price,
            sl_price=sl_price,
            lifecycle_state="planned",
            planned_at=now,
            notional_usdt=notional_usdt,
            notional_override_reason=notional_override_reason,
            extra_metadata=extra_metadata,
        )
        self._session.add(row)
        await self._session.flush()
        await self._session.refresh(row)
        return row

    async def reserve_root_planned(
        self,
        *,
        instrument_id: int,
        product: str,
        venue_host: str,
        client_order_id: str,
        side: str,
        order_type: str,
        qty: Decimal,
        price: Decimal | None,
        tp_price: Decimal | None = None,
        sl_price: Decimal | None = None,
        notional_usdt: Decimal | None = None,
        notional_override_reason: str | None = None,
        extra_metadata: dict[str, Any] | None = None,
        idempotency_metadata: dict[str, Any] | None = None,
        global_open_root_cap: int,
        now: dt.datetime,
    ) -> RootReservationResult:
        """Atomically claim a root exposure slot and insert its ``planned`` row.

        ROB-844 — closes the count→insert TOCTOU. Under a transaction-scoped
        advisory lock (serializing every reserver on the single Demo account
        scope) this re-checks, *in the same transaction*:

        1. a deterministic client-order-id replay/collision, when immutable
           idempotency metadata is supplied,
        2. the global open-*root* cap (``parent_client_order_id IS NULL`` only),
        3. an existing open *root* for this ``(product, instrument)``,

        then inserts the planned root row. Transaction ownership belongs to the
        service's dedicated reservation session: this repository neither commits
        nor rolls back its caller. A loser returns a normalized
        ``exposure_slot_taken`` without ever inserting. A constraint conflict
        (defense-in-depth partial unique index) is caught in a savepoint and
        normalized identically — no ``IntegrityError`` escapes.

        The row is always a **root** (``parent_client_order_id`` is never set
        here); close/reduce-only child legs use ``insert_planned`` and never
        consume a slot.
        """
        await self._session.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {"key": _ROOT_RESERVATION_LOCK_KEY},
        )

        stored_metadata = dict(extra_metadata or {})
        if idempotency_metadata is not None:
            immutable_metadata = dict(idempotency_metadata)
            existing = await self.get_by_client_order_id(client_order_id)
            if existing is not None:
                existing_identity = (existing.extra_metadata or {}).get(
                    _PAPER_EXECUTION_IDENTITY_KEY
                )
                if existing_identity != immutable_metadata:
                    return RootReservationResult(
                        status=RESERVATION_IDEMPOTENCY_COLLISION,
                        row=existing,
                        reason="immutable_metadata_mismatch",
                    )
                if existing.lifecycle_state in _IDEMPOTENCY_TERMINAL_STATES:
                    return RootReservationResult(
                        status=RESERVATION_REPLAYED,
                        row=existing,
                        reason="terminal_replay",
                    )
                return RootReservationResult(
                    status=RESERVATION_IDEMPOTENCY_IN_PROGRESS,
                    row=existing,
                    reason="root_inflight",
                )
            # The separately supplied immutable metadata is authoritative.  It
            # cannot be omitted or replaced inside the caller's general ledger
            # evidence dictionary.
            stored_metadata[_PAPER_EXECUTION_IDENTITY_KEY] = immutable_metadata

        roundtrip = stored_metadata.get("source") == ROUNDTRIP_TAG
        if roundtrip and (
            global_open_root_cap != 1
            or product != "usdm_futures"
            or venue_host != "demo-fapi.binance.com"
            or side != "BUY"
            or order_type != "LIMIT"
            or price is None
            or not price.is_finite()
            or price <= 0
            or not qty.is_finite()
            or qty <= 0
            or qty * price > Decimal(10)
            or notional_usdt != qty * price
        ):
            raise ValueError("invalid hk 7405 root scope")
        if roundtrip and instrument_id != await self.resolve_instrument_id(
            venue="binance", product="usdm_futures", venue_symbol="DOGEUSDT"
        ):
            raise ValueError("hk 7405 reservation requires DOGEUSDT")
        scope = (
            ROOT_SCOPE_ROUNDTRIP
            if roundtrip
            else ROOT_SCOPE_MCP_SPOT
            if stored_metadata.get("source") == MCP_SPOT_TAG
            else ROOT_SCOPE_LEGACY
        )
        global_open = await self.count_open_root_lifecycles(scope=scope)
        if global_open >= global_open_root_cap:
            return RootReservationResult(
                status=RESERVATION_EXPOSURE_SLOT_TAKEN,
                reason="global_open_root_cap",
            )

        if await self.has_open_root_lifecycle_for_instrument(
            product=product, instrument_id=instrument_id
        ):
            return RootReservationResult(
                status=RESERVATION_EXPOSURE_SLOT_TAKEN,
                reason="instrument_open_root",
            )

        row = BinanceDemoOrderLedger(
            instrument_id=instrument_id,
            product=product,
            venue_host=venue_host,
            client_order_id=client_order_id,
            parent_client_order_id=None,
            side=side,
            order_type=order_type,
            qty=qty,
            price=price,
            tp_price=tp_price,
            sl_price=sl_price,
            lifecycle_state="planned",
            planned_at=now,
            notional_usdt=notional_usdt,
            notional_override_reason=notional_override_reason,
            extra_metadata=stored_metadata or None,
        )
        try:
            # The partial-unique fallback must not poison the dedicated outer
            # transaction. The advisory lock is transaction-scoped and remains
            # held until the service exits that transaction.
            async with self._session.begin_nested():
                self._session.add(row)
                await self._session.flush()
        except IntegrityError as exc:
            # Only the named defense-in-depth open-root race is a normal slot
            # loss. FK/check/numeric/client-id failures are product or schema
            # faults and must remain visible to operators, never masquerade as
            # ``exposure_slot_taken``.
            if "uq_binance_demo_ledger_open_root" in str(exc.orig):
                return RootReservationResult(
                    status=RESERVATION_EXPOSURE_SLOT_TAKEN,
                    reason="unique_conflict",
                )
            raise

        return RootReservationResult(status=RESERVATION_RESERVED, row=row)

    async def count_open_root_lifecycles(
        self, *, roundtrip: bool = False, scope: str | None = None
    ) -> int:
        """Count blocking roots within one cap scope.

        Scopes are disjoint: ``roundtrip`` (hk 7405 tag), ``mcp_spot`` (hk 8701
        tag) and ``legacy`` (every other root, e.g. TREND). ``roundtrip=True``
        is kept as the hk 7405 spelling of ``scope="roundtrip"``.
        """
        if scope is None:
            scope = ROOT_SCOPE_ROUNDTRIP if roundtrip else ROOT_SCOPE_LEGACY
        source = BinanceDemoOrderLedger.extra_metadata["source"].as_string()
        if scope == ROOT_SCOPE_ROUNDTRIP:
            scope_clause = source == ROUNDTRIP_TAG
        elif scope == ROOT_SCOPE_MCP_SPOT:
            scope_clause = source == MCP_SPOT_TAG
        elif scope == ROOT_SCOPE_LEGACY:
            scope_clause = and_(
                source.is_distinct_from(ROUNDTRIP_TAG),
                source.is_distinct_from(MCP_SPOT_TAG),
            )
        else:
            raise ValueError(f"unknown open-root scope: {scope!r}")
        count = await self._session.scalar(
            select(func.count())
            .select_from(BinanceDemoOrderLedger)
            .where(
                BinanceDemoOrderLedger.parent_client_order_id.is_(None),
                BinanceDemoOrderLedger.lifecycle_state.in_(OPEN_LIFECYCLE_STATES),
                scope_clause,
            )
        )
        return count or 0

    async def has_open_root_lifecycle_for_instrument(
        self, *, product: str, instrument_id: int
    ) -> bool:
        """True if a blocking *root* lifecycle exists for ``(product, instrument)``.

        Root-only so a close/reduce-only child never blocks a genuine re-entry
        and, conversely, never occupies the per-instrument root slot (ROB-844).
        """
        count = await self._session.scalar(
            select(func.count())
            .select_from(BinanceDemoOrderLedger)
            .where(
                BinanceDemoOrderLedger.product == product,
                BinanceDemoOrderLedger.instrument_id == instrument_id,
                BinanceDemoOrderLedger.parent_client_order_id.is_(None),
                BinanceDemoOrderLedger.lifecycle_state.in_(OPEN_LIFECYCLE_STATES),
            )
        )
        return (count or 0) > 0

    async def open_spot_mcp_root(
        self, instrument_id: int
    ) -> BinanceDemoOrderLedger | None:
        row = BinanceDemoOrderLedger
        return await self._session.scalar(
            select(row).where(
                row.instrument_id == instrument_id,
                row.product == "spot",
                row.venue_host == "demo-api.binance.com",
                row.parent_client_order_id.is_(None),
                row.lifecycle_state.in_(OPEN_LIFECYCLE_STATES),
                row.extra_metadata["source"].astext == MCP_SPOT_TAG,
            )
        )

    async def open_e1_spot_positions(self) -> dict[str, OwnedPosition]:
        """Read proven base residuals for open E1 roots, including working exits."""
        row = BinanceDemoOrderLedger
        fingerprint = row.extra_metadata["credential_fingerprint"].astext
        roots = await self._session.execute(
            select(CryptoInstrument.venue_symbol, fingerprint, row.client_order_id)
            .join(CryptoInstrument, CryptoInstrument.id == row.instrument_id)
            .where(
                row.parent_client_order_id.is_(None),
                row.lifecycle_state == "filled",
                row.side == "BUY",
                row.product == "spot",
                row.venue_host == "demo-api.binance.com",
                row.extra_metadata["source"].astext == MCP_SPOT_TAG,
                fingerprint != "",
                CryptoInstrument.venue == "binance",
                CryptoInstrument.product == "spot",
                CryptoInstrument.quote_asset == "USDT",
            )
        )
        positions: dict[str, OwnedPosition] = {}
        for symbol, account_fingerprint, root_id in roots.all():
            position = await self.e1_position(
                symbol=symbol,
                account_ref=f"binance_spot_demo:{account_fingerprint}",
                root_id=root_id,
            )
            if position is not None and position.residual > 0:
                positions[symbol] = position
        return positions

    async def has_e1_entry_exposure(self, symbol: str) -> bool:
        return bool(
            await self._session.scalar(
                _E1_ENTRY_EXPOSURE,
                {"symbol": symbol, "open_states": OPEN_LIFECYCLE_STATES},
            )
        )

    async def e1_position(
        self,
        *,
        symbol: str,
        account_ref: str,
        root_id: str | None = None,
        exclude_key: str = "",
    ) -> OwnedPosition | None:
        """Read proven inventory and active debits using the same root identity."""
        row = (
            await self._session.execute(
                _E1_POSITION,
                {
                    "symbol": symbol,
                    "account_ref": account_ref,
                    "fingerprint": credential_fingerprint(account_ref),
                    "root_id": root_id,
                    "root_marker": ":root:",
                    "exclude_key": exclude_key,
                },
            )
        ).one_or_none()
        if row is None or row.acquired is None:
            return None
        ceiling = row.exit_price_ceiling
        if ceiling is not None and (not ceiling.is_finite() or ceiling <= 0):
            ceiling = None
        return OwnedPosition(
            row.root_id,
            row.acquired,
            row.settled,
            row.working,
            row.unresolved,
            exit_price_ceiling=ceiling,
            exit_plan_id=row.exit_plan_id if ceiling is not None else None,
        )

    async def get_by_client_order_id(
        self, client_order_id: str, *, for_update: bool = False
    ) -> BinanceDemoOrderLedger | None:
        """Return the row matching ``client_order_id`` or ``None``."""
        stmt = select(BinanceDemoOrderLedger).where(
            BinanceDemoOrderLedger.client_order_id == client_order_id
        )
        if for_update:
            # ``FOR UPDATE`` acquires the database lock but SQLAlchemy otherwise
            # reuses an already-loaded identity-map instance without refreshing
            # its attributes. A long-lived executor session could therefore
            # validate a stale ``planned`` state after a reconciler committed
            # ``reconciled`` and overwrite the terminal truth. Populate the
            # locked row from the database unconditionally before transition
            # validation (ROB-844).
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def rows_with_instruments_by_ids(
        self, ids: list[int], *, for_update: bool = False
    ) -> dict[int, tuple[BinanceDemoOrderLedger, CryptoInstrument | None]]:
        """Rows keyed by primary key, each with its instrument identity (#1268).

        ``for_update`` locks the ledger rows only (never the shared instrument
        rows) and repopulates them from the database, for the same stale
        identity-map reason as :meth:`get_by_client_order_id`.
        """
        if not ids:
            return {}
        stmt = (
            select(BinanceDemoOrderLedger, CryptoInstrument)
            .outerjoin(
                CryptoInstrument,
                CryptoInstrument.id == BinanceDemoOrderLedger.instrument_id,
            )
            .where(BinanceDemoOrderLedger.id.in_(ids))
        )
        if for_update:
            stmt = stmt.with_for_update(of=BinanceDemoOrderLedger).execution_options(
                populate_existing=True
            )
        result = await self._session.execute(stmt)
        return {int(row.id): (row, instrument) for row, instrument in result.all()}

    # ------------------------------------------------------------------
    # Read-only queries (ROB-307 ledger-backed durable scalping state §4).
    # ------------------------------------------------------------------

    async def resolve_instrument_id(
        self, *, venue: str, product: str, venue_symbol: str
    ) -> int | None:
        """Map a ``(venue, product, venue_symbol)`` triple to instrument id."""
        return await self._session.scalar(
            select(CryptoInstrument.id).where(
                CryptoInstrument.venue == venue,
                CryptoInstrument.product == product,
                CryptoInstrument.venue_symbol == venue_symbol,
            )
        )

    async def resolve_or_create_instrument(
        self,
        *,
        venue: str,
        product: str,
        venue_symbol: str,
        base_asset: str,
        quote_asset: str,
    ) -> int:
        """Resolve an instrument identity, inserting it idempotently if absent."""
        inserted_id = await self._session.scalar(
            pg_insert(CryptoInstrument)
            .values(
                venue=venue,
                product=product,
                venue_symbol=venue_symbol,
                base_asset=base_asset,
                quote_asset=quote_asset,
                status="active",
            )
            .on_conflict_do_nothing(index_elements=["venue", "product", "venue_symbol"])
            .returning(CryptoInstrument.id)
        )
        if inserted_id is not None:
            return inserted_id
        existing_id = await self.resolve_instrument_id(
            venue=venue, product=product, venue_symbol=venue_symbol
        )
        if existing_id is None:  # pragma: no cover - DB contract corruption
            raise RuntimeError("instrument upsert completed without a resolvable row")
        return existing_id

    async def count_open_lifecycles(self) -> int:
        """Count legacy-scope blocking *root* lifecycles (read-side telemetry).

        Root-only (``parent_client_order_id IS NULL``) so a close/reduce-only
        child leg never inflates the advisory global count — the authoritative
        cap is enforced in ``reserve_root_planned`` (ROB-844).
        """
        return await self.count_open_root_lifecycles()

    async def has_open_lifecycle_for_instrument(
        self, *, product: str, instrument_id: int
    ) -> bool:
        """True if a blocking *root* lifecycle exists (read-side telemetry).

        Root-only twin of the authoritative reservation check; a close/reduce-
        only child never counts as an open lifecycle (ROB-844).
        """
        return await self.has_open_root_lifecycle_for_instrument(
            product=product, instrument_id=instrument_id
        )

    async def count_lifecycles_since(self, *, since: dt.datetime) -> int:
        """Count lifecycles initiated (``planned_at``) at or after ``since``."""
        count = await self._session.scalar(
            select(func.count())
            .select_from(BinanceDemoOrderLedger)
            .where(BinanceDemoOrderLedger.planned_at >= since)
        )
        return count or 0

    async def latest_close_at_for_instrument(
        self, *, product: str, instrument_id: int
    ) -> dt.datetime | None:
        return await self._session.scalar(
            select(func.max(BinanceDemoOrderLedger.closed_at)).where(
                BinanceDemoOrderLedger.product == product,
                BinanceDemoOrderLedger.instrument_id == instrument_id,
            )
        )

    async def closed_rows_since(
        self, *, since: dt.datetime
    ) -> list[BinanceDemoOrderLedger]:
        result = await self._session.execute(
            select(BinanceDemoOrderLedger).where(
                BinanceDemoOrderLedger.closed_at >= since
            )
        )
        return list(result.scalars().all())

    # ------------------------------------------------------------------
    # Read-only observability surface (ROB-907 — binance_demo_ledger_status).
    # ------------------------------------------------------------------

    async def status_distribution(self) -> dict[str, int]:
        """Table-wide row count per ``lifecycle_state`` (all products)."""
        result = await self._session.execute(
            select(
                BinanceDemoOrderLedger.lifecycle_state,
                func.count(),
            ).group_by(BinanceDemoOrderLedger.lifecycle_state)
        )
        return dict(result.all())

    async def list_recent(
        self, *, limit: int, lifecycle_state: str | None = None
    ) -> list[BinanceDemoOrderLedger]:
        """Most recently updated rows, newest first, optionally state-filtered."""
        stmt = select(BinanceDemoOrderLedger).order_by(
            BinanceDemoOrderLedger.updated_at.desc()
        )
        if lifecycle_state is not None:
            stmt = stmt.where(BinanceDemoOrderLedger.lifecycle_state == lifecycle_state)
        stmt = stmt.limit(limit)
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def e1_recovery_rows(
        self, *, older_than: dt.datetime, now: dt.datetime, fingerprint: str, limit: int
    ) -> list[BinanceDemoOrderLedger]:
        ledger = BinanceDemoOrderLedger
        metadata = ledger.extra_metadata
        rows = await self._session.scalars(
            select(ledger)
            .where(
                ledger.product == "spot",
                ledger.venue_host == "demo-api.binance.com",
                metadata["source"].as_string() == MCP_SPOT_TAG,
                metadata["credential_fingerprint"].as_string() == fingerprint,
                or_(
                    metadata["operation_owner"].as_string() == "e1",
                    metadata["e1_claim"].as_boolean().is_(True),
                ),
                or_(
                    and_(
                        ledger.lifecycle_state.in_(("planned", "previewed")),
                        ledger.updated_at <= older_than,
                        metadata["send_state"].as_string() == "claimed",
                    ),
                    and_(
                        ledger.lifecycle_state == "filled",
                        ledger.side == "BUY",
                        ledger.parent_client_order_id.is_(None),
                        metadata["dust_retry_at"].as_integer() <= int(now.timestamp()),
                    ),
                ),
            )
            .order_by(ledger.updated_at, ledger.id)
            .limit(limit)
        )
        return list(rows.all())

    async def stale_open_roots(
        self, *, older_than: dt.datetime, limit: int
    ) -> list[BinanceDemoOrderLedger]:
        """Open *root* lifecycles planned at/before ``older_than``, oldest first.

        Root-only (``parent_client_order_id IS NULL``) — a close/reduce-only
        child leg is never a stuck exposure by itself.
        """
        stmt = (
            select(BinanceDemoOrderLedger)
            .where(
                BinanceDemoOrderLedger.parent_client_order_id.is_(None),
                BinanceDemoOrderLedger.lifecycle_state.in_(OPEN_LIFECYCLE_STATES),
                BinanceDemoOrderLedger.planned_at <= older_than,
            )
            .order_by(
                BinanceDemoOrderLedger.planned_at.asc(), BinanceDemoOrderLedger.id.asc()
            )
            .limit(limit)
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def latest_activity_at(self) -> dt.datetime | None:
        """Table-wide ``max(updated_at)`` — freshness signal for the ledger."""
        return await self._session.scalar(
            select(func.max(BinanceDemoOrderLedger.updated_at))
        )

    async def update_state(
        self,
        row: BinanceDemoOrderLedger,
        *,
        new_state: str,
        now: dt.datetime,
        broker_order_id: str | None = None,
        anomaly_reason: str | None = None,
        extra_metadata_merge: dict[str, Any] | None = None,
        stamp_state: bool = True,
    ) -> BinanceDemoOrderLedger:
        """Mutate ``row`` in place to reflect a lifecycle state transition."""

        def _apply() -> None:
            row.lifecycle_state = new_state
            row.updated_at = now
            if broker_order_id is not None:
                row.broker_order_id = broker_order_id
            if anomaly_reason is not None:
                row.anomaly_reason = anomaly_reason
            # Stamp the per-state timestamp column when known. Adding a new
            # lifecycle state (e.g., PR 2 futures states) is a one-line change
            # below — and the model must grow the matching column first.
            timestamp_col_for_state = {
                "planned": "planned_at",
                "previewed": "previewed_at",
                "validated": "validated_at",
                "submitted": "submitted_at",
                "filled": "filled_at",
                "closed": "closed_at",
                "cancelled": "cancelled_at",
                "reconciled": "reconciled_at",
                "anomaly": "anomaly_at",
            }.get(new_state)
            if stamp_state and timestamp_col_for_state is not None:
                setattr(row, timestamp_col_for_state, now)
            # ``reconciled`` additionally stamps ``last_reconciled_at`` so
            # repeat reconciliations can refresh the freshness signal.
            if new_state == "reconciled":
                row.last_reconciled_at = now
            if extra_metadata_merge is not None:
                merged = dict(row.extra_metadata or {})
                merged.update(extra_metadata_merge)
                row.extra_metadata = merged

        if broker_order_id is not None:
            # Attaching a broker ack can collide with the
            # ``(product, venue_host, instrument_id, broker_order_id)``
            # partial-unique index
            # when the same ack is replayed onto a second row. Flush and, on a
            # conflict, roll back its SAVEPOINT and re-raise as a typed
            # duplicate-acknowledgement — no IntegrityError leaks to the executor
            # / MCP boundary (ROB-844). The caller's transaction can contain a
            # prior lifecycle and unrelated work, so a whole-session rollback is
            # forbidden here.
            # Capture identifying fields BEFORE the flush: a rollback below
            # expires ``row``, so reading its attributes afterwards would trigger
            # a lazy-load IO outside the async greenlet.
            product_label, venue_label, instrument_label = (
                row.product,
                row.venue_host,
                row.instrument_id,
            )
            try:
                async with self._session.begin_nested():
                    _apply()
                    await self._session.flush()
            except IntegrityError as exc:
                if "uq_binance_demo_ledger_broker_ack" in str(exc.orig):
                    raise BinanceDemoDuplicateAcknowledgement(
                        f"broker_order_id={broker_order_id!r} already acknowledged "
                        f"for product={product_label!r} venue_host={venue_label!r} "
                        f"instrument_id={instrument_label!r}"
                    ) from exc
                raise
        else:
            _apply()
            await self._session.flush()
        return row
