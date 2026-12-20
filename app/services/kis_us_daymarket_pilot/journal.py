"""Append-only event journal and atomic send admission for the P6 pilot.

``review.kis_us_daymarket_pilot_events`` is the authority for the pilot's
order count, pending/unresolved orders, open positions (at most one per
symbol), daily loss and kill switch. Every claim is committed under one
fleet-wide advisory lock before its POST; the claim's ``signal_id`` is the
client order key. A claim whose send outcome is unknown stays pending forever
and blocks new claims: it is never re-sent. ``position_report`` and ``kill``
rows are records, not orders. Rows are never updated or deleted (database
triggers refuse it).

Refused entries (hk 7561) go to a separate insert-only table,
``review.kis_us_daymarket_pilot_entry_blocks``, which the event reader never
reads: a runner from before hk 7561 can still read the event journal after a
rollback. Open positions in more than one symbol need the default-off gate
``KIS_US_DAYMARKET_PILOT_MULTI_POSITION_ENABLED``, so that state only appears
once a reader that understands it is the rollback target.
"""

import inspect
import json
import os
from collections import defaultdict
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, Protocol, cast

from app.services.brokers.kis.overseas_daytime import daytime_limit_price
from app.services.kis_us_daymarket_pilot.limits import (
    DAILY_LOSS_LIMIT_USD,
    DAILY_ORDER_LIMIT,
    ENDS,
    EXCHANGES,
    PRICE_CAP_USD,
    SYMBOLS,
    LegCost,
    daily_loss_limit_reached,
    order_quantity,
    reserve_leg_cost,
    worst_case_round_trip_loss,
)
from app.services.kis_us_daymarket_pilot.session import KST

TABLE = "review.kis_us_daymarket_pilot_events"
ENTRY_BLOCKS_TABLE = "review.kis_us_daymarket_pilot_entry_blocks"
MULTI_POSITION_GATE = "KIS_US_DAYMARKET_PILOT_MULTI_POSITION_ENABLED"
EventKind = Literal[
    "ack",
    "unresolved",
    "filled",
    "cancel_claim",
    "cancel_ack",
    "cancelled",
    "rejected",
]
_TERMINAL = frozenset({"filled", "cancelled", "rejected"})
_NON_ORDER = frozenset({"kill", "position_report"})


class PilotJournalBlocked(RuntimeError):
    """A durable pilot restriction prevented the requested transition.

    ``code`` is a closed reason a caller can record as a refused entry.
    """

    def __init__(self, message: str, code: str = "journal_blocked") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class PilotEvent:
    signal_id: str
    kind: str
    at: datetime
    payload: dict[str, Any]


@dataclass(frozen=True, slots=True)
class OpenPosition:
    signal_id: str
    symbol: str
    exchange: str
    entry_price: Decimal
    quantity: int = 1


@dataclass(frozen=True, slots=True)
class PilotSnapshot:
    killed: bool
    pending: tuple[str, ...]
    unresolved: tuple[str, ...]
    orders_today: int
    gross_realized_today: Decimal
    leg_costs_today: tuple[LegCost, ...]
    open_positions: tuple[OpenPosition, ...]
    events: tuple[PilotEvent, ...]

    def position_for(self, symbol: str) -> OpenPosition | None:
        return next((p for p in self.open_positions if p.symbol == symbol), None)

    @property
    def net_realized_today(self) -> Decimal:
        return self.gross_realized_today - sum(
            (cost.loss_gate_cost for cost in self.leg_costs_today), start=Decimal(0)
        )

    @property
    def daily_loss_limit_reached(self) -> bool:
        return daily_loss_limit_reached(self.gross_realized_today, self.leg_costs_today)


def money(value: Any, name: str) -> Decimal:
    if type(value) is not str:
        raise ValueError(f"{name} must be an exact decimal string")
    try:
        parsed = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError(f"{name} is not a decimal") from exc
    if not parsed.is_finite() or parsed <= 0:
        raise ValueError(f"{name} must be positive")
    return parsed


def claim_quantity(claim: dict[str, Any]) -> int:
    """Whole shares of a claim; claims written before hk 8217 are 1 share."""
    quantity = claim.get("quantity", 1)
    if type(quantity) is not int or quantity < 1:
        raise ValueError("pilot claim quantity must be a positive whole share count")
    return quantity


def fill_quantity(claim: dict[str, Any], fill: dict[str, Any]) -> int:
    """Filled shares of a fill event; an absent field means the claimed quantity."""
    quantity = fill.get("filled_qty", claim_quantity(claim))
    if type(quantity) is not int or quantity != claim_quantity(claim):
        raise ValueError("pilot fill quantity must equal its claimed quantity")
    return quantity


def _stamp(now: datetime) -> datetime:
    if now.utcoffset() is None:
        raise ValueError("pilot journal requires a timezone-aware clock")
    return now.astimezone(KST)


def group_order_events(events: tuple[PilotEvent, ...]) -> dict[str, list[PilotEvent]]:
    groups: dict[str, list[PilotEvent]] = defaultdict(list)
    for event in events:
        if event.kind not in _NON_ORDER:
            groups[event.signal_id].append(event)
    return dict(groups)


async def _global_kill_check(session) -> bool:
    """Fail closed when the shared realized P&L check is unavailable."""
    if session is None:
        return False
    try:
        from app.services.pilot_safety import alerts as _alerts
        from app.services.pilot_safety import check as _safety_check
    except ImportError:
        return True
    try:
        result = _safety_check.check_global_kill(
            session,
            pilot="p6",
            usd_krw=None,
            alert=_alerts.alert,
            commit_kill=False,
        )
        if inspect.isawaitable(result):
            result = await result
    except Exception:
        return True
    return bool(getattr(result, "blocked", result))


def _fee(payload: dict[str, Any]) -> Decimal | None:
    value = payload.get("broker_fee")
    if value is None:
        return None
    if type(value) is not str:
        raise ValueError("broker_fee must be an exact decimal string")
    return Decimal(value)


def build_snapshot(now: datetime, events: tuple[PilotEvent, ...]) -> PilotSnapshot:
    today = _stamp(now).date()
    pending: list[str] = []
    unresolved: list[str] = []
    costs: list[LegCost] = []
    gross = Decimal(0)
    orders_today = 0
    entries: dict[str, tuple[dict[str, Any], Decimal, int]] = {}
    exited: set[str] = set()
    for signal_id, group in group_order_events(events).items():
        claim = group[0].payload
        kinds = {event.kind for event in group}
        if not kinds & _TERMINAL:
            pending.append(signal_id)
            if "ack" not in kinds or group[-1].kind == "unresolved":
                unresolved.append(signal_id)
        fill = next((event for event in group if event.kind == "filled"), None)
        if fill is not None:
            fill_price = money(fill.payload["fill_price"], "fill_price")
            if claim["side"] == "buy":
                entries[signal_id] = (
                    claim,
                    fill_price,
                    fill_quantity(claim, fill.payload),
                )
            else:
                exited.add(claim["entry_signal_id"])
        if group[0].at.date() != today:
            continue
        orders_today += 1
        if fill is not None:
            costs.append(
                reserve_leg_cost(
                    side=claim["side"],
                    fill_price=money(fill.payload["fill_price"], "fill_price"),
                    broker_fee=_fee(fill.payload),
                    quantity=fill_quantity(claim, fill.payload),
                )
            )
            if claim["side"] == "sell":
                gross += (
                    money(fill.payload["fill_price"], "fill_price")
                    - money(claim["entry_price"], "entry_price")
                ) * fill_quantity(claim, fill.payload)
    positions: list[OpenPosition] = []
    for key, (claim, price, quantity) in entries.items():
        if key in exited:
            continue
        if any(p.symbol == claim["symbol"] for p in positions):
            # Entry requires a flat account symbol, so two open pilot entries
            # in one symbol mean the journal no longer matches the account.
            raise PilotJournalBlocked(
                "multiple pilot positions in one symbol require investigation",
                "position_investigation",
            )
        positions.append(
            OpenPosition(
                signal_id=key,
                symbol=claim["symbol"],
                exchange=claim["exchange"],
                entry_price=price,
                quantity=quantity,
            )
        )
    return PilotSnapshot(
        killed=any(event.kind == "kill" for event in events),
        pending=tuple(pending),
        unresolved=tuple(unresolved),
        orders_today=orders_today,
        gross_realized_today=gross,
        leg_costs_today=tuple(costs),
        open_positions=tuple(positions),
        events=events,
    )


def check_claim(
    snapshot: PilotSnapshot,
    signal_id: str,
    now: datetime,
    payload: dict[str, Any],
    *,
    multi_position: bool = False,
) -> None:
    """Every admission rule a new order must pass, against durable state."""
    if not signal_id.strip():
        raise ValueError("pilot claim requires a stable signal ID")
    if any(e.kind == "claim" and e.signal_id == signal_id for e in snapshot.events):
        raise PilotJournalBlocked("signal was already claimed", "already_claimed")
    if snapshot.killed:
        raise PilotJournalBlocked("pilot is killed", "killed")
    if _stamp(now).date() > ENDS:
        raise PilotJournalBlocked("pilot period ended", "pilot_period_ended")
    if snapshot.pending:
        raise PilotJournalBlocked(
            "pilot has a pending or unresolved order", "pending_order"
        )
    if snapshot.orders_today >= DAILY_ORDER_LIMIT:
        raise PilotJournalBlocked("daily order limit reached", "daily_order_limit")
    if snapshot.daily_loss_limit_reached:
        raise PilotJournalBlocked("daily loss limit reached", "daily_loss_limit")
    account_ref = payload.get("account_ref")
    if not isinstance(account_ref, str) or len(account_ref) != 64:
        raise ValueError("P6 requires a durable account reference")
    if any(
        e.kind == "claim" and e.payload.get("account_ref") != account_ref
        for e in snapshot.events
    ):
        raise PilotJournalBlocked(
            "pilot account binding differs", "account_binding_mismatch"
        )
    if payload.get("symbol") not in SYMBOLS:
        raise ValueError("pilot claim symbol is outside the locked set")
    if payload.get("exchange") not in EXCHANGES:
        raise ValueError("pilot claim requires a US exchange code")
    quantity = claim_quantity(payload)
    price = money(payload.get("price"), "price")
    if payload.get("side") == "buy" and price > PRICE_CAP_USD:
        raise ValueError("pilot claim price is above the locked cap")
    side = payload.get("side")
    if side == "buy" and quantity != order_quantity(price):
        raise ValueError("pilot buy quantity must follow the locked notional rule")
    position = snapshot.position_for(payload["symbol"])
    others = [p for p in snapshot.open_positions if p.symbol != payload["symbol"]]
    if side == "buy":
        if position is not None:
            raise PilotJournalBlocked(
                "pilot already has an open position in this symbol",
                "open_position_in_symbol",
            )
        if others and not multi_position:
            raise PilotJournalBlocked(
                "another symbol has an open pilot position and the multi-position "
                "gate is off",
                "other_symbol_position_open",
            )
        # Every open position keeps a slot for its own exit, and so does the
        # new entry: the buy needs 1 + 1 + len(open_positions) free slots.
        if snapshot.orders_today >= DAILY_ORDER_LIMIT - 1 - len(
            snapshot.open_positions
        ):
            raise PilotJournalBlocked(
                "daily order limit requires an exit slot", "exit_slot_reserved"
            )
        if payload.get("entry_signal_id") is not None:
            raise ValueError("buy claim cannot name a pilot entry")
        # An open position's exit is never sent below its entry, so its
        # remaining realized loss is bounded by its exit leg's cost.
        open_exit_costs = sum(
            (
                reserve_leg_cost(
                    side="sell", fill_price=p.entry_price, quantity=p.quantity
                ).loss_gate_cost
                for p in snapshot.open_positions
            ),
            start=Decimal(0),
        )
        projected = (
            snapshot.net_realized_today
            - open_exit_costs
            - worst_case_round_trip_loss(price, quantity)
        )
        if projected <= -DAILY_LOSS_LIMIT_USD:
            raise PilotJournalBlocked(
                "buy could breach the daily loss limit", "loss_projection"
            )
    elif side == "sell":
        if (
            position is None
            or payload.get("entry_signal_id") != position.signal_id
            or payload.get("symbol") != position.symbol
            or payload.get("entry_price") != str(position.entry_price)
            or quantity != position.quantity
        ):
            raise PilotJournalBlocked(
                "sell must match the open filled pilot entry", "exit_mismatch"
            )
        # A sell (first attempt or retry) may not spend the slot reserved for
        # another open position that has not tried its exit this KST day.
        today = _stamp(now).date()
        tried_today = {
            e.payload.get("entry_signal_id")
            for e in snapshot.events
            if e.kind == "claim"
            and e.payload.get("side") == "sell"
            and e.at.date() == today
        }
        waiting = [p for p in others if p.signal_id not in tried_today]
        if snapshot.orders_today >= DAILY_ORDER_LIMIT - len(waiting):
            raise PilotJournalBlocked(
                "daily order limit keeps a slot for each other open position",
                "exit_slot_reserved",
            )
    else:
        raise ValueError("pilot claim requires buy or sell side")


def check_append(
    group: list[PilotEvent] | None, kind: str, now: datetime, payload: dict[str, Any]
) -> dict[str, Any]:
    if not group:
        raise PilotJournalBlocked("signal has no durable claim")
    if _stamp(now) < group[-1].at:
        raise ValueError("pilot event time precedes the last event")
    kinds = {event.kind for event in group}
    if kinds & _TERMINAL:
        raise PilotJournalBlocked("signal is already terminal", "already_terminal")
    claim = group[0].payload
    if kind == "ack":
        order_no = payload.get("order_no")
        if not isinstance(order_no, str) or not order_no.strip():
            raise ValueError("ack requires a broker order number")
        previous = next((e for e in group if e.kind == "ack"), None)
        if previous is not None and previous.payload["order_no"] != order_no:
            raise PilotJournalBlocked("confirmed broker identity changed")
    elif kind == "cancel_claim":
        if "ack" not in kinds or "cancel_claim" in kinds:
            raise PilotJournalBlocked(
                "cancel requires a confirmed order and no previous attempt"
            )
    elif kind == "cancel_ack":
        if "cancel_claim" not in kinds or "cancel_ack" in kinds:
            raise PilotJournalBlocked("cancel ACK requires one cancel claim")
    elif kind in ("filled", "cancelled"):
        if "ack" not in kinds:
            raise PilotJournalBlocked(f"{kind} requires a confirmed order")
        if kind == "filled":
            fill_price = money(payload.get("fill_price"), "fill_price")
            fill_quantity(claim, payload)
            _fee(payload)
            limit = daytime_limit_price(money(claim["price"], "price"))
            if (claim["side"] == "buy" and fill_price > limit) or (
                claim["side"] == "sell" and fill_price < limit
            ):
                raise ValueError("fill price contradicts its claimed limit")
    elif kind not in ("unresolved", "rejected"):
        raise ValueError("unknown pilot event")
    return payload


def same_terminal(group: list[PilotEvent], kind: str, payload: dict[str, Any]) -> bool:
    """True when ``group`` already holds this exact terminal evidence.

    Two runs can observe the same broker outcome of one order; the second
    record of identical evidence is a no-op, never an error (hk 7561).
    """
    previous = next((e for e in group if e.kind in _TERMINAL), None)
    if previous is None or previous.kind != kind:
        return False
    if kind != "filled":
        return True
    return money(previous.payload.get("fill_price"), "fill_price") == money(
        payload.get("fill_price"), "fill_price"
    ) and previous.payload.get("filled_qty") == payload.get("filled_qty")


@dataclass(frozen=True, slots=True)
class EntryBlock:
    signal_id: str
    at: datetime
    symbol: str
    reason: str
    payload: dict[str, Any]


class JournalTx(Protocol):
    async def read(self) -> tuple[PilotEvent, ...]: ...

    async def write(self, event: PilotEvent) -> None: ...

    async def write_entry_block(self, block: EntryBlock) -> None: ...


class JournalStorage(Protocol):
    def locked(self) -> AbstractAsyncContextManager[JournalTx]: ...


class _PostgresTx:
    def __init__(self, db: Any) -> None:
        self._db = db

    async def read(self) -> tuple[PilotEvent, ...]:
        from sqlalchemy import text

        rows = await self._db.execute(
            text(f"SELECT signal_id, kind, at, payload FROM {TABLE} ORDER BY seq")
        )
        return tuple(
            PilotEvent(signal_id, kind, _stamp(at), payload)
            for signal_id, kind, at, payload in rows
        )

    async def write(self, event: PilotEvent) -> None:
        from sqlalchemy import text

        await self._db.execute(
            text(
                f"INSERT INTO {TABLE} (signal_id, kind, at, payload) "
                "VALUES (:signal_id, :kind, :at, CAST(:payload AS jsonb))"
            ),
            {
                "signal_id": event.signal_id,
                "kind": event.kind,
                "at": event.at,
                "payload": json.dumps(event.payload, allow_nan=False),
            },
        )

    async def write_entry_block(self, block: EntryBlock) -> None:
        from sqlalchemy import text

        await self._db.execute(
            text(
                f"INSERT INTO {ENTRY_BLOCKS_TABLE} "
                "(signal_id, at, symbol, reason, payload) "
                "VALUES (:signal_id, :at, :symbol, :reason, CAST(:payload AS jsonb))"
            ),
            {
                "signal_id": block.signal_id,
                "at": block.at,
                "symbol": block.symbol,
                "reason": block.reason,
                "payload": json.dumps(block.payload, allow_nan=False),
            },
        )


class PostgresJournalStorage:
    def __init__(self, session_factory: Callable[[], Any] | None = None) -> None:
        self._session_factory = session_factory

    @asynccontextmanager
    async def locked(self) -> AsyncIterator[JournalTx]:
        from sqlalchemy import text

        factory = self._session_factory
        if factory is None:
            from app.core.db import AsyncSessionLocal

            factory = AsyncSessionLocal
        async with factory() as db, db.begin():
            await db.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
            await db.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": TABLE},
            )
            yield _PostgresTx(db)


class PilotJournal:
    def __init__(self, storage: JournalStorage | None = None) -> None:
        self._storage = storage or PostgresJournalStorage()

    async def snapshot(self, now: datetime) -> PilotSnapshot:
        async with self._storage.locked() as tx:
            return build_snapshot(now, await tx.read())

    async def global_kill_blocked(self) -> bool:
        """Once-per-run read of the shared hk 7441 global-loss gate.

        The check runs under the journal's advisory lock so it sees the same
        durable state a claim admission would. ``True`` refuses new entries
        only; exit and recovery paths must keep running.
        """
        async with self._storage.locked() as tx:
            return await _global_kill_check(getattr(tx, "_db", None))

    async def claim(
        self,
        signal_id: str,
        now: datetime,
        payload: dict[str, Any],
    ) -> None:
        async with self._storage.locked() as tx:
            check_claim(
                build_snapshot(now, await tx.read()),
                signal_id,
                now,
                payload,
                multi_position=os.environ.get(MULTI_POSITION_GATE) == "true",
            )
            from app.services.pilot_safety.kill_store import entry_blocked_at_fence

            blocked = payload.get("side") == "buy" and await entry_blocked_at_fence(
                getattr(tx, "_db", None)
            )
            if not blocked:
                await tx.write(PilotEvent(signal_id, "claim", _stamp(now), payload))
        if blocked:
            raise PilotJournalBlocked(
                "global loss kill blocks new entries", "global_loss_kill"
            )

    async def append(
        self, signal_id: str, kind: EventKind, now: datetime, payload: dict[str, Any]
    ) -> None:
        async with self._storage.locked() as tx:
            group = group_order_events(await tx.read()).get(signal_id)
            if group and kind in _TERMINAL and same_terminal(group, kind, payload):
                return
            checked = check_append(group, kind, now, payload)
            await tx.write(PilotEvent(signal_id, kind, _stamp(now), checked))

    async def report_position(
        self, signal_id: str, now: datetime, payload: dict[str, Any]
    ) -> None:
        """Record an unintended carried position; it never closes anything."""
        async with self._storage.locked() as tx:
            await tx.write(
                PilotEvent(signal_id, "position_report", _stamp(now), payload)
            )

    async def report_position_once(
        self, signal_id: str, now: datetime, payload: dict[str, Any]
    ) -> None:
        """Record a position_report once per signal and reason."""
        async with self._storage.locked() as tx:
            if any(
                event.kind == "position_report"
                and event.signal_id == signal_id
                and event.payload.get("reason") == payload.get("reason")
                for event in await tx.read()
            ):
                return
            await tx.write(
                PilotEvent(signal_id, "position_report", _stamp(now), payload)
            )

    async def record_entry_block(
        self, signal_id: str, now: datetime, payload: dict[str, Any]
    ) -> None:
        """Record why the requested symbol's entry was not sent; not an order."""
        symbol, reason = payload.get("symbol"), payload.get("reason")
        if (
            not signal_id.strip()
            or symbol not in SYMBOLS
            or not isinstance(reason, str)
            or not reason
        ):
            raise ValueError("entry block requires a signal ID, symbol and reason")
        async with self._storage.locked() as tx:
            await tx.write_entry_block(
                EntryBlock(signal_id, _stamp(now), symbol, reason, payload)
            )

    async def kill(self, now: datetime) -> None:
        async with self._storage.locked() as tx:
            if not any(event.kind == "kill" for event in await tx.read()):
                await tx.write(PilotEvent("", "kill", _stamp(now), {}))


def side_of(group: list[PilotEvent]) -> Literal["buy", "sell"]:
    return cast(Literal["buy", "sell"], group[0].payload["side"])
