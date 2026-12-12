"""ROB-298 — Public write surface for the unified Binance Demo ledger.

All ledger writes go through this service. The repository
(``BinanceDemoLedgerRepository``) is module-internal; the AST-scanning
test ``test_repository_import_boundary_enforced`` in
``tests/services/brokers/binance/demo/test_ledger_service.py`` fails if
any ``app/**`` module outside this file imports it.

State machine (locked transition table; service raises
``BinanceDemoInvalidStateTransition`` on any illegal move)::

    planned    → previewed | cancelled | anomaly
    previewed  → validated | cancelled | anomaly
    validated  → submitted | cancelled | anomaly
    submitted  → filled    | cancelled | anomaly
    filled     → closed    | anomaly
    closed     → reconciled| anomaly
    cancelled  → reconciled| anomaly
    reconciled → (terminal)
    anomaly    → (terminal)

``product`` is restricted to ``{"spot", "usdm_futures"}`` and validated
on insert; anything else raises ``BinanceDemoInvalidProduct``. PR 1
writes only ``"spot"`` rows; PR 2 will activate ``"usdm_futures"``.
"""

from __future__ import annotations

import datetime as dt
from decimal import ROUND_DOWN, Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
)

from app.core.binance_demo_lifecycle import (
    LedgerEvidence,
    OwnedPosition,
    floor_exit_price,
    is_e1,
)
from app.models.binance_demo_order_ledger import BinanceDemoOrderLedger
from app.models.crypto_instruments import CryptoInstrument
from app.services.brokers.binance.demo.errors import (
    BinanceDemoInvalidProduct,
    BinanceDemoInvalidStateTransition,
)
from app.services.brokers.binance.demo.ledger.repository import (
    ROUNDTRIP_TAG as ROUNDTRIP_TAG,
)
from app.services.brokers.binance.demo.ledger.repository import (
    BinanceDemoLedgerRepository,
    RootReservationResult,
)

_ALLOWED_PRODUCTS = frozenset({"spot", "usdm_futures"})
_IMMUTABLE_FILL_METADATA_KEYS = frozenset(
    {"filled_qty", "filled_avg_price", "fee_usdt", "base_net_quantity"}
)

# Locked transition table — single source of truth for legal moves.
_ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "planned": frozenset({"previewed", "cancelled", "anomaly"}),
    "previewed": frozenset({"validated", "cancelled", "anomaly"}),
    "validated": frozenset({"submitted", "cancelled", "anomaly"}),
    "submitted": frozenset({"filled", "cancelled", "anomaly"}),
    "filled": frozenset({"closed", "anomaly"}),
    "closed": frozenset({"reconciled", "anomaly"}),
    "cancelled": frozenset({"reconciled", "anomaly"}),
    "reconciled": frozenset(),
    "anomaly": frozenset(),
}


class BinanceDemoLedgerService:
    """Service-only write surface for ``binance_demo_order_ledger``."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        reservation_session_factory: async_sessionmaker[AsyncSession] | None = None,
    ) -> None:
        self._repo = BinanceDemoLedgerRepository(session)
        self._owner_session = session
        self._reservation_session_factory = reservation_session_factory

    @staticmethod
    def _reject_premature_fill_metadata(
        metadata: dict[str, Any] | None,
    ) -> None:
        if metadata and _IMMUTABLE_FILL_METADATA_KEYS.intersection(metadata):
            raise BinanceDemoInvalidStateTransition(
                "immutable fill actuals may only be written at the filled transition"
            )

    @staticmethod
    def _validate_fill_metadata_merge(
        row: BinanceDemoOrderLedger,
        *,
        new_state: str,
        metadata: dict[str, Any] | None,
    ) -> None:
        if not metadata:
            return
        incoming_keys = _IMMUTABLE_FILL_METADATA_KEYS.intersection(metadata)
        if not incoming_keys:
            return
        existing = row.extra_metadata or {}
        for key in incoming_keys:
            if new_state == "filled":
                if key in existing and existing[key] != metadata[key]:
                    raise BinanceDemoInvalidStateTransition(
                        f"immutable fill actual {key!r} conflicts with existing value"
                    )
                continue
            if key not in existing or existing[key] != metadata[key]:
                raise BinanceDemoInvalidStateTransition(
                    f"immutable fill actual {key!r} cannot be changed or backfilled"
                )

    def _get_reservation_session_factory(
        self,
    ) -> async_sessionmaker[AsyncSession]:
        """Resolve the independent transaction factory only when it is needed."""
        if self._reservation_session_factory is not None:
            return self._reservation_session_factory
        bind = getattr(self._owner_session, "bind", None)
        if isinstance(bind, AsyncConnection):
            # A session bound to a connection would otherwise reuse the caller's
            # transaction. Use its owning engine to obtain a new connection.
            bind = bind.engine
        if not isinstance(bind, AsyncEngine):
            raise TypeError(
                "root reservation requires an AsyncEngine-bound session or an "
                "explicit reservation_session_factory"
            )
        self._reservation_session_factory = async_sessionmaker(
            bind, expire_on_commit=False
        )
        return self._reservation_session_factory

    def independent_session_factory(self) -> async_sessionmaker[AsyncSession]:
        """Factory for short DB work that must not pin the owner connection.

        The executor uses this for its read-only risk snapshot before identity
        creation and reservation. Closing that read session before the next
        step prevents N concurrent owner sessions from each holding one pooled
        connection while waiting for a second connection (ROB-844 review).
        """
        return self._get_reservation_session_factory()

    async def get_by_client_order_id(
        self, client_order_id: str, *, for_update: bool = False
    ) -> BinanceDemoOrderLedger | None:
        return await self._repo.get_by_client_order_id(
            client_order_id, for_update=for_update
        )

    async def rows_with_instruments_by_ids(
        self, ids: list[int], *, for_update: bool = False
    ) -> dict[int, tuple[BinanceDemoOrderLedger, CryptoInstrument | None]]:
        """Read exact rows by primary key with their instrument (#1268).

        Read-only. ``for_update`` row-locks the ledger rows inside the caller's
        transaction so an operator lever can re-verify them before it moves
        them through the ``record_*`` transitions below.
        """
        return await self._repo.rows_with_instruments_by_ids(
            list(ids), for_update=for_update
        )

    # ------------------------------------------------------------------
    # Read-only surface (ROB-307 ledger-backed durable scalping state §4).
    # No writes; delegates to the service-internal repository.
    # ------------------------------------------------------------------

    async def resolve_instrument_id(
        self, *, venue: str, product: str, venue_symbol: str
    ) -> int | None:
        return await self._repo.resolve_instrument_id(
            venue=venue, product=product, venue_symbol=venue_symbol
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
        """Durably resolve/create identity without owning the caller transaction."""
        if product not in _ALLOWED_PRODUCTS:
            raise BinanceDemoInvalidProduct(
                f"product={product!r} not in {sorted(_ALLOWED_PRODUCTS)}"
            )
        factory = self._get_reservation_session_factory()
        async with factory() as identity_session:
            async with identity_session.begin():
                return await BinanceDemoLedgerRepository(
                    identity_session
                ).resolve_or_create_instrument(
                    venue=venue,
                    product=product,
                    venue_symbol=venue_symbol,
                    base_asset=base_asset,
                    quote_asset=quote_asset,
                )

    async def count_open_lifecycles(self) -> int:
        return await self._repo.count_open_lifecycles()

    async def has_open_lifecycle_for_instrument(
        self, *, product: str, instrument_id: int
    ) -> bool:
        return await self._repo.has_open_lifecycle_for_instrument(
            product=product, instrument_id=instrument_id
        )

    async def count_lifecycles_since(self, *, since: dt.datetime) -> int:
        return await self._repo.count_lifecycles_since(since=since)

    async def latest_close_at_for_instrument(
        self, *, product: str, instrument_id: int
    ) -> dt.datetime | None:
        return await self._repo.latest_close_at_for_instrument(
            product=product, instrument_id=instrument_id
        )

    async def closed_rows_since(
        self, *, since: dt.datetime
    ) -> list[BinanceDemoOrderLedger]:
        return await self._repo.closed_rows_since(since=since)

    # ------------------------------------------------------------------
    # Read-only observability surface (ROB-907 — binance_demo_ledger_status).
    # ------------------------------------------------------------------

    async def status_distribution(self) -> dict[str, int]:
        return await self._repo.status_distribution()

    async def list_recent(
        self, *, limit: int, lifecycle_state: str | None = None
    ) -> list[BinanceDemoOrderLedger]:
        return await self._repo.list_recent(
            limit=limit, lifecycle_state=lifecycle_state
        )

    async def stale_open_roots(
        self, *, older_than: dt.datetime, limit: int
    ) -> list[BinanceDemoOrderLedger]:
        return await self._repo.stale_open_roots(older_than=older_than, limit=limit)

    async def latest_activity_at(self) -> dt.datetime | None:
        return await self._repo.latest_activity_at()

    async def record_planned(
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
        """Insert a new ledger row in ``planned`` state.

        Validates ``product`` against the allowed enum before touching
        the DB; an unknown ``product`` raises
        ``BinanceDemoInvalidProduct`` and never inserts a row.
        """
        if product not in _ALLOWED_PRODUCTS:
            raise BinanceDemoInvalidProduct(
                f"product={product!r} not in {sorted(_ALLOWED_PRODUCTS)}"
            )
        self._reject_premature_fill_metadata(extra_metadata)
        return await self._repo.insert_planned(
            instrument_id=instrument_id,
            product=product,
            venue_host=venue_host,
            client_order_id=client_order_id,
            side=side,
            order_type=order_type,
            qty=qty,
            price=price,
            tp_price=tp_price,
            sl_price=sl_price,
            parent_client_order_id=parent_client_order_id,
            notional_usdt=notional_usdt,
            notional_override_reason=notional_override_reason,
            extra_metadata=extra_metadata,
            now=now,
        )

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
        """Atomically reserve a root exposure slot + insert its planned row.

        The single authoritative claim for a new root lifecycle (ROB-844): it
        re-checks the global open-root cap and the per-instrument open root
        *inside one advisory-locked transaction* and inserts the planned root,
        so concurrent TaskIQ / MCP / websocket submits cannot both pass. Returns
        a stable :class:`RootReservationResult`. Deterministic callers may also
        receive ``replayed`` / ``idempotency_in_progress`` /
        ``idempotency_collision`` before cap checks; the caller submits to the
        broker only when the status is ``reserved``.

        Validates ``product`` first; an unknown product raises
        ``BinanceDemoInvalidProduct`` before any lock/DB work.
        """
        if product not in _ALLOWED_PRODUCTS:
            raise BinanceDemoInvalidProduct(
                f"product={product!r} not in {sorted(_ALLOWED_PRODUCTS)}"
            )
        self._reject_premature_fill_metadata(extra_metadata)
        factory = self._get_reservation_session_factory()
        async with factory() as reservation_session:
            async with reservation_session.begin():
                reservation_repo = BinanceDemoLedgerRepository(reservation_session)
                return await reservation_repo.reserve_root_planned(
                    instrument_id=instrument_id,
                    product=product,
                    venue_host=venue_host,
                    client_order_id=client_order_id,
                    side=side,
                    order_type=order_type,
                    qty=qty,
                    price=price,
                    tp_price=tp_price,
                    sl_price=sl_price,
                    notional_usdt=notional_usdt,
                    notional_override_reason=notional_override_reason,
                    extra_metadata=extra_metadata,
                    idempotency_metadata=idempotency_metadata,
                    global_open_root_cap=global_open_root_cap,
                    now=now,
                )

    # ------------------------------------------------------------------
    # Durable claim surface (ROB-298 / D2) — independently committed.
    #
    # ``record_planned`` writes into the *caller's* transaction and only
    # flushes, so a caller that sends to a broker and then dies before its own
    # commit leaves no row at all. For a writer whose whole safety argument is
    # "a restart must see the prior attempt", that ordering is backwards: the
    # claim has to be committed *before* the send, in a transaction the caller
    # cannot roll back.
    #
    # These two methods use the same independent-session machinery
    # ``reserve_root_planned`` already relies on. They are additive; every
    # existing method keeps its current transaction semantics.
    #
    # Deliberately not named ``record_*``. That prefix is a signed contract
    # (ROB-1271 C3-4): the ``record_*`` set *is* the writer/state map, one
    # method per typed lifecycle state, and a second method writing ``planned``
    # would make the map ambiguous at exactly the place a reader is told to
    # read it off. This is a durable claim, not a state transition.
    # ------------------------------------------------------------------

    async def commit_planned_claim(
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
        notional_usdt: Decimal | None = None,
        extra_metadata: dict[str, Any] | None = None,
        now: dt.datetime,
    ) -> str:
        """Insert a ``planned`` row and **commit it** in its own transaction.

        Returns the committed row's ``client_order_id`` rather than the ORM
        object: the object belongs to a session that closes here, and handing it
        back would invite a caller to read it after detachment.
        """
        if product not in _ALLOWED_PRODUCTS:
            raise BinanceDemoInvalidProduct(
                f"product={product!r} not in {sorted(_ALLOWED_PRODUCTS)}"
            )
        self._reject_premature_fill_metadata(extra_metadata)
        factory = self._get_reservation_session_factory()
        async with factory() as claim_session:
            async with claim_session.begin():
                row = await BinanceDemoLedgerRepository(claim_session).insert_planned(
                    instrument_id=instrument_id,
                    product=product,
                    venue_host=venue_host,
                    client_order_id=client_order_id,
                    side=side,
                    order_type=order_type,
                    qty=qty,
                    price=price,
                    notional_usdt=notional_usdt,
                    extra_metadata=extra_metadata,
                    now=now,
                )
                return str(row.client_order_id)

    async def committed_lifecycle_state(self, client_order_id: str) -> str | None:
        """Read one row's state through an **independent** transaction.

        Reading through the owner session would see the owner's own uncommitted
        work, which is exactly what a durability check must not do. Going out to
        a separate transaction means a returned state is one that survived a
        commit and is visible to any other process.
        """
        factory = self._get_reservation_session_factory()
        async with factory() as read_session:
            row = await BinanceDemoLedgerRepository(
                read_session
            ).get_by_client_order_id(client_order_id)
            return None if row is None else str(row.lifecycle_state)

    async def _transition(
        self,
        *,
        client_order_id: str,
        new_state: str,
        now: dt.datetime,
        broker_order_id: str | None = None,
        anomaly_reason: str | None = None,
        extra_metadata_merge: dict[str, Any] | None = None,
    ) -> BinanceDemoOrderLedger:
        # Lock before validating the transition. This prevents a stale ORM read
        # from overwriting a concurrent reconciler's terminal release after it
        # drops its row lock.
        row = await self._repo.get_by_client_order_id(client_order_id, for_update=True)
        if row is None:
            raise BinanceDemoInvalidStateTransition(
                f"no ledger row for client_order_id={client_order_id!r}"
            )
        allowed = _ALLOWED_TRANSITIONS.get(row.lifecycle_state, frozenset())
        if new_state not in allowed:
            raise BinanceDemoInvalidStateTransition(
                f"{row.lifecycle_state!r} → {new_state!r} not allowed "
                f"(allowed from {row.lifecycle_state!r}: {sorted(allowed)})"
            )
        if (
            new_state == "cancelled"
            and broker_order_id is not None
            and row.broker_order_id not in (None, broker_order_id)
        ):
            raise BinanceDemoInvalidStateTransition(
                "cancel evidence has a different order id"
            )
        self._validate_fill_metadata_merge(
            row,
            new_state=new_state,
            metadata=extra_metadata_merge,
        )
        return await self._repo.update_state(
            row,
            new_state=new_state,
            now=now,
            broker_order_id=broker_order_id,
            anomaly_reason=anomaly_reason,
            extra_metadata_merge=extra_metadata_merge,
        )

    async def record_previewed(
        self,
        *,
        client_order_id: str,
        now: dt.datetime,
        extra_metadata_merge: dict[str, Any] | None = None,
    ) -> BinanceDemoOrderLedger:
        return await self._transition(
            client_order_id=client_order_id,
            new_state="previewed",
            now=now,
            extra_metadata_merge=extra_metadata_merge,
        )

    async def record_validated(
        self,
        *,
        client_order_id: str,
        now: dt.datetime,
        extra_metadata_merge: dict[str, Any] | None = None,
    ) -> BinanceDemoOrderLedger:
        return await self._transition(
            client_order_id=client_order_id,
            new_state="validated",
            now=now,
            extra_metadata_merge=extra_metadata_merge,
        )

    async def record_submitted(
        self,
        *,
        client_order_id: str,
        broker_order_id: str,
        now: dt.datetime,
        extra_metadata_merge: dict[str, Any] | None = None,
    ) -> BinanceDemoOrderLedger:
        return await self._transition(
            client_order_id=client_order_id,
            new_state="submitted",
            broker_order_id=broker_order_id,
            now=now,
            extra_metadata_merge=extra_metadata_merge,
        )

    async def record_filled(
        self,
        *,
        client_order_id: str,
        now: dt.datetime,
        extra_metadata_merge: dict[str, Any] | None = None,
    ) -> BinanceDemoOrderLedger:
        return await self._transition(
            client_order_id=client_order_id,
            new_state="filled",
            now=now,
            extra_metadata_merge=extra_metadata_merge,
        )

    async def record_closed(
        self,
        *,
        client_order_id: str,
        now: dt.datetime,
        extra_metadata_merge: dict[str, Any] | None = None,
    ) -> BinanceDemoOrderLedger:
        return await self._transition(
            client_order_id=client_order_id,
            new_state="closed",
            now=now,
            extra_metadata_merge=extra_metadata_merge,
        )

    async def open_spot_mcp_root(
        self, instrument_id: int
    ) -> BinanceDemoOrderLedger | None:
        return await self._repo.open_spot_mcp_root(instrument_id)

    async def has_e1_entry_exposure(self, symbol: str) -> bool:
        """Read committed E1 buy claims and open roots in one snapshot."""
        return await self._repo.has_e1_entry_exposure(symbol)

    async def e1_evidence(
        self,
        cid: str,
        *,
        intent_id: UUID,
        child_id: int,
        child_key: str,
        fingerprint: str,
    ) -> LedgerEvidence | None:
        row = await self.get_by_client_order_id(cid)
        if row is None:
            return None
        meta = row.extra_metadata or {}
        if meta.get("credential_fingerprint") != fingerprint:
            return LedgerEvidence("account_mismatch", None, None, None)
        if (
            not is_e1(meta)
            or meta.get("source") != "hk8701-binance-demo-mcp"
            or row.product != "spot"
            or row.venue_host != "demo-api.binance.com"
            or (
                meta.get("operation_owner") == "e1"
                and (
                    meta.get("execution_intent_id") != str(intent_id)
                    or meta.get("execution_child_id") != child_id
                    or meta.get("execution_child_key") != child_key
                )
            )
        ):
            return LedgerEvidence("ownership_unproven", None, None, None)
        return LedgerEvidence(
            row.lifecycle_state,
            row.broker_order_id,
            meta.get("send_state"),
            fingerprint,
            legacy_cancel_id=meta.get("cancel_evidence", {}).get("broker_order_id")
            if row.lifecycle_state == "cancelled"
            and meta.get("cancel_evidence", {}).get("executed_qty") == "0"
            else None,
        )

    async def record_e1_partial_cancel(
        self,
        cid: str,
        *,
        broker_order_id: str,
        receipt: dict[str, str],
        now: dt.datetime,
    ) -> None:
        """Preserve a verified terminal cancel while its trades remain unsettled."""
        row = await self.get_by_client_order_id(cid, for_update=True)
        meta = (row.extra_metadata or {}) if row is not None else {}
        if (
            row is None
            or row.product != "spot"
            or row.venue_host != "demo-api.binance.com"
            or not is_e1(meta)
            or row.lifecycle_state not in {"validated", "submitted"}
            or row.broker_order_id not in (None, broker_order_id)
            or meta.get("partial_cancel_receipt") not in (None, receipt)
        ):
            raise BinanceDemoInvalidStateTransition(
                "partial cancellation identity changed"
            )
        await self._repo.update_state(
            row,
            new_state="submitted",
            now=now,
            broker_order_id=broker_order_id,
            stamp_state=row.lifecycle_state == "validated",
            extra_metadata_merge={"partial_cancel_receipt": receipt},
        )

    async def e1_recovery_rows(
        self, *, older_than: dt.datetime, now: dt.datetime, fingerprint: str, limit: int
    ) -> list[BinanceDemoOrderLedger]:
        return await self._repo.e1_recovery_rows(
            older_than=older_than, now=now, fingerprint=fingerprint, limit=limit
        )

    async def set_e1_dust_retry(
        self, cid: str, *, retry_at: dt.datetime | None, now: dt.datetime
    ) -> None:
        root = await self.get_by_client_order_id(cid, for_update=True)
        if (
            root is None
            or root.lifecycle_state != "filled"
            or not is_e1(root.extra_metadata or {})
        ):
            return
        due = int(retry_at.timestamp()) if retry_at is not None else None
        if (root.extra_metadata or {}).get("dust_retry_at") == due:
            return
        await self._repo.update_state(
            root,
            new_state="filled",
            now=now,
            stamp_state=False,
            extra_metadata_merge={"dust_retry_at": due},
        )

    async def repair_e1_cancel_id(
        self, cid: str, *, broker_order_id: str, now: dt.datetime
    ) -> None:
        row = await self.get_by_client_order_id(cid, for_update=True)
        meta = (row.extra_metadata or {}) if row is not None else {}
        evidence = meta.get("cancel_evidence", {})
        if (
            row is None
            or row.lifecycle_state != "cancelled"
            or row.broker_order_id is not None
            or not is_e1(meta)
            or evidence.get("executed_qty") != "0"
            or evidence.get("broker_order_id") != broker_order_id
        ):
            raise BinanceDemoInvalidStateTransition(
                "legacy cancellation identity changed"
            )
        await self._repo.update_state(
            row,
            new_state="cancelled",
            broker_order_id=broker_order_id,
            now=now,
            stamp_state=False,
            extra_metadata_merge={"cancel_id_reverified_at": now.isoformat()},
        )

    async def open_e1_spot_positions(self) -> dict[str, OwnedPosition]:
        """Read E1-proven open Spot Demo positions and exit ceilings by symbol."""
        return await self._repo.open_e1_spot_positions()

    async def e1_position(
        self,
        *,
        symbol: str,
        account_ref: str,
        root_id: str | None = None,
        exclude_key: str = "",
    ) -> OwnedPosition | None:
        return await self._repo.e1_position(
            symbol=symbol,
            account_ref=account_ref,
            root_id=root_id,
            exclude_key=exclude_key,
        )

    async def settle_owned_root(
        self,
        root_id: str,
        *,
        symbol: str,
        fingerprint: str,
        now: dt.datetime,
        step_size: Decimal | None,
        min_qty: Decimal | None,
        min_notional: Decimal | None,
        max_price: Decimal | None,
        min_price: Decimal | None,
        tick_size: Decimal | None,
    ) -> str | None:
        """Evaluate one projection under the root lock after any terminal receipt."""
        root = await self._repo.get_by_client_order_id(root_id, for_update=True)
        if root is None or root.lifecycle_state != "filled":
            return "not_filled"
        position = await self.e1_position(
            symbol=symbol,
            account_ref=f"binance_spot_demo:{fingerprint}",
            root_id=root_id,
        )
        if position is None or position.unresolved or position.working != 0:
            return "settlement_unproven"
        residual = position.acquired - position.settled
        if not residual.is_finite() or residual < 0:
            return "settlement_inconsistent"
        proof = {"closed_by": "spot_demo_settlement"}
        if residual:
            if not (
                step_size is not None
                and step_size.is_finite()
                and step_size > 0
                and min_qty is not None
                and min_qty.is_finite()
                and min_qty > 0
            ):
                return "residual_unproven"
            if residual >= min_qty:
                executable = min_qty + step_size * (
                    (residual - min_qty) / step_size
                ).to_integral_value(rounding=ROUND_DOWN)
                if not (
                    max_price is not None
                    and max_price.is_finite()
                    and max_price >= 0
                    and min_notional is not None
                    and min_notional.is_finite()
                    and min_notional > 0
                ):
                    return "residual_unproven"
                ceiling = max_price
                basis = "exchange_info_price_filter"
                if position.exit_price_ceiling is not None and (
                    max_price == 0 or position.exit_price_ceiling <= max_price
                ):
                    ceiling = position.exit_price_ceiling
                    basis = "entry_plan_exit_ceiling"
                    proof["dust_exit_plan_id"] = position.exit_plan_id
                    proof["dust_exchange_max_price"] = format(max_price, "f")
                if min_price is None or tick_size is None:
                    return "residual_unproven"
                highest_tick = floor_exit_price(
                    ceiling, min_price=min_price, tick_size=tick_size
                )
                if highest_tick is None:
                    return "residual_unproven"
                if executable * highest_tick >= min_notional:
                    return "close_legs_smaller_than_position"
                proof["dust_price_ceiling"] = format(highest_tick, "f")
                proof["dust_price_tick"] = format(tick_size, "f")
                proof["dust_min_price"] = format(min_price, "f")
                proof["dust_price_basis"] = basis
                proof["dust_min_notional"] = format(min_notional, "f")
            proof["unsellable_base_dust"] = format(residual, "f")
            proof["dust_lot_step"] = format(step_size, "f")
            proof["dust_min_qty"] = format(min_qty, "f")
        await self.record_closed(
            client_order_id=root_id, now=now, extra_metadata_merge=proof
        )
        return None

    async def record_cancelled(
        self,
        *,
        client_order_id: str,
        now: dt.datetime,
        broker_order_id: str | None = None,
        extra_metadata_merge: dict[str, Any] | None = None,
    ) -> BinanceDemoOrderLedger:
        return await self._transition(
            client_order_id=client_order_id,
            new_state="cancelled",
            now=now,
            broker_order_id=broker_order_id,
            extra_metadata_merge=extra_metadata_merge,
        )

    async def record_reconciled(
        self,
        *,
        client_order_id: str,
        now: dt.datetime,
        extra_metadata_merge: dict[str, Any] | None = None,
    ) -> BinanceDemoOrderLedger:
        return await self._transition(
            client_order_id=client_order_id,
            new_state="reconciled",
            now=now,
            extra_metadata_merge=extra_metadata_merge,
        )

    async def record_anomaly(
        self,
        *,
        client_order_id: str,
        reason: str,
        now: dt.datetime,
        extra_metadata_merge: dict[str, Any] | None = None,
    ) -> BinanceDemoOrderLedger:
        return await self._transition(
            client_order_id=client_order_id,
            new_state="anomaly",
            anomaly_reason=reason,
            now=now,
            extra_metadata_merge=extra_metadata_merge,
        )
