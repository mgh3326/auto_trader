"""Append-only event journal and atomic send admission for the P6 pilot.

``review.kis_us_daymarket_pilot_events`` is the authority for the pilot's
order count, pending/unresolved orders, open position, daily loss and kill
switch. Every claim is committed under one fleet-wide advisory lock before its
POST; the claim's ``signal_id`` is the client order key. A claim whose send
outcome is unknown stays pending forever and blocks new claims: it is never
re-sent. Rows are never updated or deleted (database triggers refuse it).
"""

import inspect
import json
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
    QUANTITY,
    SYMBOLS,
    LegCost,
    daily_loss_limit_reached,
    reserve_leg_cost,
    worst_case_round_trip_loss,
)
from app.services.kis_us_daymarket_pilot.session import KST

TABLE = "review.kis_us_daymarket_pilot_events"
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
    """A durable pilot restriction prevented the requested transition."""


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


@dataclass(frozen=True, slots=True)
class PilotSnapshot:
    killed: bool
    pending: tuple[str, ...]
    unresolved: tuple[str, ...]
    orders_today: int
    gross_realized_today: Decimal
    leg_costs_today: tuple[LegCost, ...]
    open_position: OpenPosition | None
    events: tuple[PilotEvent, ...]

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


async def _global_kill_check(
    session: Any,
    *,
    marks: dict[tuple[str, str], Decimal | None],
    usd_krw: Decimal | None,
) -> bool:
    """Shared hk 7441 global-loss gate for new entries; fail closed.

    ``session`` is the database session behind the locked journal tx (``None``
    for the in-memory storage used in tests — that storage has no shared
    tables, so it is treated as not deployed and tests stub this seam
    directly). Any unreadable mark, FX quote, or check failure means
    unknown, and unknown blocks. The layer is imported lazily so the
    journal still works while it is not deployed.
    """
    if session is None:
        return False
    try:
        from app.services.pilot_safety import alerts as _alerts
        from app.services.pilot_safety import check as _safety_check
    except ImportError:
        return False
    try:
        result = _safety_check.check_global_kill(
            session,
            pilot="p6",
            marks=marks,
            usd_krw=usd_krw,
            alert=_alerts.alert,
            commit_kill=False,
        )
        if inspect.isawaitable(result):
            result = await result
    except Exception:
        return True
    return bool(getattr(result, "blocked", result))


def _open_position_value_cap() -> Decimal:
    """P6 open-position value cap (one share at the locked USD price cap)."""
    from app.services.pilot_safety.caps import open_position_value_cap

    return open_position_value_cap("p6")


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
    entries: dict[str, tuple[dict[str, Any], Decimal]] = {}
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
                entries[signal_id] = (claim, fill_price)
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
                )
            )
            if claim["side"] == "sell":
                gross += money(fill.payload["fill_price"], "fill_price") - money(
                    claim["entry_price"], "entry_price"
                )
    open_entries = [key for key in entries if key not in exited]
    if len(open_entries) > 1:
        raise PilotJournalBlocked("multiple pilot positions require investigation")
    position = None
    if open_entries:
        claim, price = entries[open_entries[0]]
        position = OpenPosition(
            signal_id=open_entries[0],
            symbol=claim["symbol"],
            exchange=claim["exchange"],
            entry_price=price,
        )
    return PilotSnapshot(
        killed=any(event.kind == "kill" for event in events),
        pending=tuple(pending),
        unresolved=tuple(unresolved),
        orders_today=orders_today,
        gross_realized_today=gross,
        leg_costs_today=tuple(costs),
        open_position=position,
        events=events,
    )


def check_claim(
    snapshot: PilotSnapshot, signal_id: str, now: datetime, payload: dict[str, Any]
) -> None:
    """Every admission rule a new order must pass, against durable state."""
    if not signal_id.strip():
        raise ValueError("pilot claim requires a stable signal ID")
    if any(e.kind == "claim" and e.signal_id == signal_id for e in snapshot.events):
        raise PilotJournalBlocked("signal was already claimed")
    if snapshot.killed:
        raise PilotJournalBlocked("pilot is killed")
    if _stamp(now).date() > ENDS:
        raise PilotJournalBlocked("pilot period ended")
    if snapshot.pending:
        raise PilotJournalBlocked("pilot has a pending or unresolved order")
    if snapshot.orders_today >= DAILY_ORDER_LIMIT:
        raise PilotJournalBlocked("daily order limit reached")
    if snapshot.daily_loss_limit_reached:
        raise PilotJournalBlocked("daily loss limit reached")
    account_ref = payload.get("account_ref")
    if not isinstance(account_ref, str) or len(account_ref) != 64:
        raise ValueError("P6 requires a durable account reference")
    if any(
        e.kind == "claim" and e.payload.get("account_ref") != account_ref
        for e in snapshot.events
    ):
        raise PilotJournalBlocked("pilot account binding differs")
    if payload.get("symbol") not in SYMBOLS:
        raise ValueError("pilot claim symbol is outside the locked set")
    if payload.get("exchange") not in EXCHANGES:
        raise ValueError("pilot claim requires a US exchange code")
    if payload.get("quantity") != QUANTITY:
        raise ValueError("pilot claim quantity must be exactly one share")
    price = money(payload.get("price"), "price")
    if payload.get("side") == "buy" and price > PRICE_CAP_USD:
        raise ValueError("pilot claim price is above the locked cap")
    side = payload.get("side")
    position = snapshot.open_position
    if side == "buy":
        # hk 7441: the journal-proved unsold position value may never meet
        # the shared open-position cap before a new entry is admitted.
        if (
            position is not None
            and position.entry_price * QUANTITY >= _open_position_value_cap()
        ):
            raise PilotJournalBlocked("open position value cap reached")
        if position is not None:
            raise PilotJournalBlocked("pilot already has an open position")
        if snapshot.orders_today >= DAILY_ORDER_LIMIT - 1:
            raise PilotJournalBlocked("daily order limit requires an exit slot")
        if payload.get("entry_signal_id") is not None:
            raise ValueError("buy claim cannot name a pilot entry")
        projected = snapshot.net_realized_today - worst_case_round_trip_loss(price)
        if projected <= -DAILY_LOSS_LIMIT_USD:
            raise PilotJournalBlocked("buy could breach the daily loss limit")
    elif side == "sell":
        if (
            position is None
            or payload.get("entry_signal_id") != position.signal_id
            or payload.get("symbol") != position.symbol
            or payload.get("entry_price") != str(position.entry_price)
        ):
            raise PilotJournalBlocked("sell must match the open filled pilot entry")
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
        raise PilotJournalBlocked("signal is already terminal")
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
            _fee(payload)
            limit = daytime_limit_price(money(claim["price"], "price"))
            if (claim["side"] == "buy" and fill_price > limit) or (
                claim["side"] == "sell" and fill_price < limit
            ):
                raise ValueError("fill price contradicts its claimed limit")
    elif kind not in ("unresolved", "rejected"):
        raise ValueError("unknown pilot event")
    return payload


class JournalTx(Protocol):
    async def read(self) -> tuple[PilotEvent, ...]: ...

    async def write(self, event: PilotEvent) -> None: ...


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

    async def global_kill_blocked(
        self,
        *,
        marks: dict[tuple[str, str], Decimal | None],
        usd_krw: Decimal | None,
    ) -> bool:
        """Once-per-run read of the shared hk 7441 global-loss gate.

        The check runs under the journal's advisory lock so it sees the same
        durable state a claim admission would. ``True`` refuses new entries
        only; exit and recovery paths must keep running.
        """
        async with self._storage.locked() as tx:
            return await _global_kill_check(
                getattr(tx, "_db", None), marks=marks, usd_krw=usd_krw
            )

    async def claim(
        self,
        signal_id: str,
        now: datetime,
        payload: dict[str, Any],
        *,
        marks: dict[tuple[str, str], Decimal | None] | None = None,
        usd_krw: Decimal | None = None,
    ) -> None:
        async with self._storage.locked() as tx:
            check_claim(build_snapshot(now, await tx.read()), signal_id, now, payload)
            # hk 7441: the shared global-loss kill is re-checked under the
            # same advisory lock so a kill committed between the runner's
            # read and this admission still refuses a new entry. Exits and
            # recovery claims are admitted regardless.
            blocked = payload.get("side") == "buy" and await _global_kill_check(
                getattr(tx, "_db", None), marks=marks or {}, usd_krw=usd_krw
            )
            if not blocked and payload.get("side") == "buy":
                from app.services.pilot_safety.kill_store import entry_blocked_at_fence

                blocked = await entry_blocked_at_fence(getattr(tx, "_db", None))
            if not blocked:
                await tx.write(PilotEvent(signal_id, "claim", _stamp(now), payload))
        if blocked:
            raise PilotJournalBlocked("global loss kill blocks new entries")

    async def append(
        self, signal_id: str, kind: EventKind, now: datetime, payload: dict[str, Any]
    ) -> None:
        async with self._storage.locked() as tx:
            group = group_order_events(await tx.read()).get(signal_id)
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

    async def kill(self, now: datetime) -> None:
        async with self._storage.locked() as tx:
            if not any(event.kind == "kill" for event in await tx.read()):
                await tx.write(PilotEvent("", "kill", _stamp(now), {}))


def side_of(group: list[PilotEvent]) -> Literal["buy", "sell"]:
    return cast(Literal["buy", "sell"], group[0].payload["side"])
