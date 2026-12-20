"""Durable event history and atomic send admission for the KIS NXT pilot."""

import inspect
import json
from collections import defaultdict
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Literal, cast

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.kis_live_p2_costs import (
    FillCost,
    daily_loss_limit_reached,
    reserve_fill_cost,
)
from app.services.kis_live_p2_evidence import KST, session_deadlines
from app.services.kis_live_p2_limits import (
    P2_ENDS,
    P2_PRICE_CAP,
    P2_SYMBOLS,
    p2_order_quantity,
)
from app.services.kis_live_p2_resolve import (
    ALREADY_RESOLVED,
    ATTESTED_TERMINAL_SOURCE,
    RESOLVED,
    evaluate_resolve,
)

DAILY_ORDER_LIMIT = 20
_UNRESOLVED_NOTICE_RETRY_DELAY = timedelta(minutes=1)
EventKind = Literal[
    "ack",
    "unresolved",
    "filled",
    "cancel_claim",
    "cancel_ack",
    "cancelled",
    "rejected",
    "cost_update",
]
_TERMINAL = frozenset({"filled", "cancelled", "rejected"})


class PilotJournalBlocked(RuntimeError):
    """A durable pilot restriction prevented the requested transition.

    ``code`` is a closed refusal name (hk 8288) an E1 caller records as its
    child's not_sent reason; the P2 runner reads only the message.
    """

    def __init__(self, message: str, code: str = "pilot_refused") -> None:
        super().__init__(message)
        self.code = code


BROKERS = ("kis", "toss")
# Toss routes KR orders through its integrated (SOR) route. Only the NXT
# premarket is guaranteed to execute on NXT (hk 7435).
TOSS_SESSIONS = ("nxt_pre",)


def payload_quantity(payload: dict[str, Any]) -> int:
    """Whole-share quantity of a leg; events written before hk 8217 are 1 share."""
    quantity = payload.get("quantity", 1)
    if type(quantity) is not int or quantity < 1:
        raise ValueError("pilot event quantity must be a positive whole share count")
    return quantity


def claim_broker(payload: dict[str, Any]) -> str:
    """Broker of a claim; claims written before hk 7435 are KIS claims."""
    return payload.get("broker", "kis")


P2_RUNNER_ORIGIN = "p2_runner"
E1_ORIGIN = "e1"
ORIGINS = (P2_RUNNER_ORIGIN, E1_ORIGIN)


def claim_origin(payload: dict[str, Any]) -> str:
    """Writer of a claim; claims without the key are P2 runner claims (hk 8457)."""
    return payload.get("origin", P2_RUNNER_ORIGIN)


def check_envelope(now: datetime, payload: dict[str, Any]) -> None:
    """The P2 envelope every origin's claim must satisfy (hk 8457).

    Fixed symbols, the end date, an NXT matching session and, for a buy, the
    session's new-order window. Runs before any write.
    """
    if claim_origin(payload) not in ORIGINS:
        raise ValueError("pilot claim names an unknown origin")
    if payload.get("symbol") not in P2_SYMBOLS:
        raise PilotJournalBlocked(
            "symbol is outside the fixed P2 list", "pilot_envelope_refused"
        )
    session = payload.get("session")
    if session not in ("nxt_pre", "nxt_after"):
        raise ValueError("pilot claim requires an NXT matching session")
    local = now.astimezone(KST)
    if local.date() > P2_ENDS:
        raise PilotJournalBlocked("P2 period has ended", "pilot_envelope_refused")
    if payload.get("side") == "buy":
        deadlines = session_deadlines(session, local)
        if not deadlines.opens <= local < deadlines.new_order_cutoff:
            raise PilotJournalBlocked(
                "buy is outside the session new-order window", "pilot_envelope_refused"
            )


@dataclass(frozen=True, slots=True)
class PilotEvent:
    signal_id: str
    kind: str
    at: datetime
    payload: dict[str, Any]


@dataclass(frozen=True, slots=True)
class PilotSnapshot:
    killed: bool
    unresolved: tuple[str, ...]
    pending: tuple[str, ...]
    orders_today: int
    daily_loss_limit_reached: bool
    events: tuple[PilotEvent, ...]


def _stamp(now: datetime) -> datetime:
    if now.utcoffset() is None:
        raise ValueError("pilot journal requires a timezone-aware clock")
    return now.astimezone(KST)


def _is_notice_event(event: PilotEvent) -> bool:
    return event.kind == "unresolved" and "notice_state" in event.payload


def group_order_events(
    events: tuple[PilotEvent, ...], *, include_notices: bool = False
) -> dict[str, list[PilotEvent]]:
    groups: dict[str, list[PilotEvent]] = defaultdict(list)
    for event in events:
        if event.kind in {"kill", "buy_ceiling"}:
            continue
        if include_notices or not _is_notice_event(event):
            groups[event.signal_id].append(event)
    return dict(groups)


async def _global_kill_check(db) -> bool:
    """Fail closed when the shared realized P&L check is unavailable."""
    try:
        from app.services.pilot_safety import alerts as _alerts
        from app.services.pilot_safety import check as _safety_check
    except ImportError:
        return True
    try:
        result = _safety_check.check_global_kill(
            db,
            pilot="p2",
            usd_krw=None,
            alert=_alerts.alert,
            commit_kill=False,
        )
        if inspect.isawaitable(result):
            result = await result
    except Exception:
        return True
    return bool(getattr(result, "blocked", result))


def _reported_cost(payload: dict[str, Any], key: str) -> Decimal | None:
    value = payload.get(key)
    if value is None:
        return None
    if type(value) is not str:
        raise ValueError(f"{key} must be an exact decimal string")
    return Decimal(value)


def _cost(payload: dict[str, Any]) -> FillCost:
    return reserve_fill_cost(
        side=cast(Literal["buy", "sell"], payload.get("side")),
        fill_price=payload["fill_price"],
        quantity=payload_quantity(payload),
        broker_fee=_reported_cost(payload, "broker_fee"),
        broker_tax=_reported_cost(payload, "broker_tax"),
    )


def _with_cost(payload: dict[str, Any], cost: FillCost) -> dict[str, Any]:
    return payload | {
        "broker_fee": str(cost.broker_fee) if cost.broker_fee is not None else None,
        "broker_tax": str(cost.broker_tax) if cost.broker_tax is not None else None,
        "reserved_cost": str(cost.reserved),
        "loss_gate_cost": str(cost.loss_gate_cost),
        "cost_basis": cost.cost_basis,
    }


def _snapshot(now: datetime, events: tuple[PilotEvent, ...]) -> PilotSnapshot:
    today = now.astimezone(KST).date()
    pending: list[str] = []
    unresolved: list[str] = []
    costs: list[FillCost] = []
    gross = Decimal(0)
    orders_today = 0
    for signal_id, group in group_order_events(events).items():
        kinds = {event.kind for event in group}
        if not kinds & _TERMINAL:
            pending.append(signal_id)
            if "ack" not in kinds or group[-1].kind == "unresolved":
                unresolved.append(signal_id)
        if group[0].at.date() != today:
            continue
        orders_today += 1
        fill = next((event for event in group if event.kind == "filled"), None)
        if fill is not None:
            latest_cost = group[-1] if group[-1].kind == "cost_update" else fill
            costs.append(_cost(fill.payload | latest_cost.payload))
            gross += Decimal(fill.payload["gross_realized_pnl"])
    return PilotSnapshot(
        killed=any(event.kind == "kill" for event in events),
        unresolved=tuple(unresolved),
        pending=tuple(pending),
        orders_today=orders_today,
        daily_loss_limit_reached=daily_loss_limit_reached(gross, tuple(costs)),
        events=events,
    )


def _check_position_admission(snapshot: PilotSnapshot, payload: dict[str, Any]) -> None:
    groups = group_order_events(snapshot.events)
    entries = {}
    exited = set()
    for signal_id, group in groups.items():
        fill = next((event for event in group if event.kind == "filled"), None)
        if fill is None:
            continue
        order = group[0].payload
        if order["side"] == "buy":
            entries[signal_id] = (
                order["symbol"],
                fill.payload["fill_price"],
                claim_broker(order),
                payload_quantity(fill.payload),
                claim_origin(order),
                order.get("strategy"),
            )
        else:
            exited.add(order["entry_signal_id"])
    open_entries = entries.keys() - exited
    side = payload.get("side")
    symbol = payload.get("symbol")
    if (
        not isinstance(symbol, str)
        or len(symbol) != 6
        or not symbol.isascii()
        or not symbol.isdecimal()
    ):
        raise ValueError("pilot claim requires a six-digit symbol")
    limit = payload.get("price")
    if type(limit) is not int or not 0 < limit <= P2_PRICE_CAP:
        raise ValueError("pilot claim requires a limit in the locked price range")
    if payload.get("session") not in ("nxt_pre", "nxt_after"):
        raise ValueError("pilot claim requires an NXT matching session")
    quantity = payload.get("quantity", 1)
    if type(quantity) is not int or quantity < 1:
        raise ValueError("pilot claim requires a positive whole share quantity")
    if side == "buy":
        if quantity != p2_order_quantity(limit):
            raise ValueError("pilot buy quantity must follow the locked notional rule")
        if open_entries:
            raise PilotJournalBlocked(
                "pilot already has an open position", "pilot_position_open"
            )
        if snapshot.orders_today >= DAILY_ORDER_LIMIT - 1:
            raise PilotJournalBlocked(
                "daily order limit requires an exit slot", "pilot_daily_order_limit"
            )
        if payload.get("entry_signal_id") is not None:
            raise ValueError("buy claim cannot name a pilot entry")
    elif side == "sell":
        entry = payload.get("entry_signal_id")
        if (
            not isinstance(entry, str)
            or entry not in open_entries
            or entries[entry]
            != (
                payload.get("symbol"),
                payload.get("entry_price"),
                claim_broker(payload),
                quantity,
                claim_origin(payload),
                payload.get("strategy"),
            )
        ):
            raise PilotJournalBlocked(
                "sell must match the open filled pilot entry",
                "pilot_sell_entry_mismatch",
            )
    else:
        raise ValueError("pilot claim requires buy or sell side")


class PilotJournal:
    def __init__(
        self, *, session_factory: Callable[[], AsyncSession] | None = None
    ) -> None:
        self._session_factory = session_factory

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[AsyncSession]:
        factory = self._session_factory
        if factory is None:
            from app.core.db import AsyncSessionLocal

            factory = AsyncSessionLocal
        async with factory() as db, db.begin():
            # A fresh statements snapshot after waiting for the fleet-wide writer.
            await db.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
            await db.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": "review.kis_live_p2_nxt_events"},
            )
            yield db

    @staticmethod
    async def _read(db: AsyncSession) -> tuple[PilotEvent, ...]:
        rows = await db.execute(
            text(
                "SELECT signal_id, kind, at, payload "
                "FROM review.kis_live_p2_nxt_events ORDER BY seq"
            )
        )
        return tuple(
            PilotEvent(signal_id, kind, _stamp(at), payload)
            for signal_id, kind, at, payload in rows
        )

    @staticmethod
    async def _write(
        db: AsyncSession,
        signal_id: str,
        kind: str,
        now: datetime,
        payload: dict[str, Any],
    ) -> None:
        await db.execute(
            text(
                "INSERT INTO review.kis_live_p2_nxt_events (signal_id, kind, at, payload) "
                "VALUES (:signal_id, :kind, :at, CAST(:payload AS jsonb))"
            ),
            {
                "signal_id": signal_id,
                "kind": kind,
                "at": _stamp(now),
                "payload": json.dumps(payload, allow_nan=False),
            },
        )

    async def snapshot(self, now: datetime) -> PilotSnapshot:
        _stamp(now)
        async with self._transaction() as db:
            return _snapshot(now, await self._read(db))

    async def global_kill_blocked(self) -> bool:
        """Once-per-run read of the shared hk 7441 global-loss gate.

        The check runs under the journal's advisory lock so it sees the same
        durable state a claim admission would. ``True`` refuses new entries
        only; exit and recovery paths must keep running.
        """
        async with self._transaction() as db:
            return await _global_kill_check(db)

    async def claim(
        self,
        signal_id: str,
        now: datetime,
        payload: dict[str, Any],
    ) -> None:
        _stamp(now)
        if not signal_id.strip():
            raise ValueError("pilot claim requires a stable signal ID")
        async with self._transaction() as db:
            snapshot = _snapshot(now, await self._read(db))
            if any(
                event.kind == "claim" and event.signal_id == signal_id
                for event in snapshot.events
            ):
                raise PilotJournalBlocked(
                    "signal was already claimed", "pilot_signal_claimed"
                )
            if snapshot.killed:
                raise PilotJournalBlocked("pilot is killed", "pilot_killed")
            if snapshot.pending:
                raise PilotJournalBlocked(
                    "pilot has a pending or unresolved order", "pilot_order_pending"
                )
            if snapshot.orders_today >= DAILY_ORDER_LIMIT:
                raise PilotJournalBlocked(
                    "daily order limit reached", "pilot_daily_order_limit"
                )
            if snapshot.daily_loss_limit_reached:
                raise PilotJournalBlocked(
                    "daily loss limit reached", "pilot_daily_loss_limit"
                )
            account_ref = payload.get("account_ref")
            if not isinstance(account_ref, str) or len(account_ref) != 64:
                raise ValueError("P2 requires a durable account reference")
            broker = claim_broker(payload)
            if broker not in BROKERS:
                raise ValueError("pilot claim names an unknown broker")
            if broker == "toss":
                client_order_id = payload.get("client_order_id")
                if payload.get("session") not in TOSS_SESSIONS:
                    raise PilotJournalBlocked(
                        "Toss cannot guarantee NXT execution in this session",
                        "pilot_envelope_refused",
                    )
                if not isinstance(client_order_id, str) or not client_order_id:
                    raise ValueError("Toss claim requires its clientOrderId")
            check_envelope(now, payload)
            # The binding is per broker: each broker reaches its own account.
            if any(
                event.kind == "claim"
                and claim_broker(event.payload) == broker
                and event.payload.get("account_ref") != account_ref
                for event in snapshot.events
            ):
                raise PilotJournalBlocked(
                    "pilot account binding differs", "pilot_account_binding"
                )
            _check_position_admission(snapshot, payload)
            from app.services.pilot_safety.kill_store import entry_blocked_at_fence

            blocked = payload.get("side") == "buy" and await entry_blocked_at_fence(db)
            if not blocked:
                await self._write(db, signal_id, "claim", now, payload)
        if blocked:
            raise PilotJournalBlocked(
                "global loss kill blocks new entries", "pilot_global_kill"
            )

    async def kill(self, now: datetime) -> None:
        async with self._transaction() as db:
            if not any(event.kind == "kill" for event in await self._read(db)):
                await self._write(db, "", "kill", now, {})

    async def observe_buy_ceiling(
        self, signal_id: str, now: datetime, payload: dict[str, Any]
    ) -> None:
        async with self._transaction() as db:
            if not any(
                event.kind == "buy_ceiling" and event.signal_id == signal_id
                for event in await self._read(db)
            ):
                await self._write(db, signal_id, "buy_ceiling", now, payload)

    async def append(
        self, signal_id: str, kind: EventKind, now: datetime, payload: dict[str, Any]
    ) -> None:
        async with self._transaction() as db:
            group = group_order_events(await self._read(db)).get(signal_id)
            if not group:
                raise PilotJournalBlocked("signal has no durable claim")
            if now.utcoffset() is None or now < group[-1].at:
                raise ValueError("pilot event time precedes the last event")
            kinds = {event.kind for event in group}
            if kind == "cost_update":
                if "filled" not in kinds:
                    raise PilotJournalBlocked("cost update requires a fill")
                fill = next(event for event in group if event.kind == "filled")
                previous = group[-1].payload
                reported = {
                    key: _reported_cost(payload, key)
                    if payload.get(key) is not None
                    else _reported_cost(previous, key)
                    for key in ("broker_fee", "broker_tax")
                }
                cost = reserve_fill_cost(
                    side=fill.payload["side"],
                    fill_price=fill.payload["fill_price"],
                    quantity=payload_quantity(fill.payload),
                    **reported,
                )
                payload = _with_cost(payload, cost)
            elif kinds & _TERMINAL:
                raise PilotJournalBlocked("signal is already terminal")
            elif kind == "ack":
                order = group[0].payload
                keys = (
                    ("order_no", "client_order_id")
                    if claim_broker(order) == "toss"
                    else ("order_no", "branch_no")
                )
                identity = tuple(payload.get(key) for key in keys)
                if any(
                    not isinstance(value, str) or not value.strip()
                    for value in identity
                ):
                    raise ValueError("ack requires broker order and branch numbers")
                if (
                    claim_broker(order) == "toss"
                    and payload["client_order_id"] != order["client_order_id"]
                ):
                    raise PilotJournalBlocked("Toss ACK names another clientOrderId")
                previous = next((event for event in group if event.kind == "ack"), None)
                if previous is not None and identity != tuple(
                    previous.payload[key] for key in keys
                ):
                    raise PilotJournalBlocked("confirmed broker identity changed")
            elif kind == "cancel_claim":
                if "ack" not in kinds or "cancel_claim" in kinds:
                    raise PilotJournalBlocked(
                        "cancel requires a confirmed order and no previous attempt"
                    )
            elif kind == "cancel_ack":
                if "cancel_claim" not in kinds or "cancel_ack" in kinds:
                    raise PilotJournalBlocked("cancel ACK requires one cancel claim")
            elif kind == "filled":
                if "ack" not in kinds:
                    raise PilotJournalBlocked("fill requires a confirmed order")
                order = group[0].payload
                if payload.get("side") != order["side"]:
                    raise ValueError("fill side differs from its claim")
                cost = _cost(payload)
                fill_price = payload["fill_price"]
                limit = order["price"]
                if payload_quantity(payload) != payload_quantity(order):
                    raise ValueError("fill quantity differs from its claim")
                if (order["side"] == "buy" and fill_price > limit) or (
                    order["side"] == "sell" and fill_price < limit
                ):
                    raise ValueError("fill price contradicts its claimed limit")
                gross = (
                    (fill_price - order["entry_price"]) * payload_quantity(order)
                    if order["side"] == "sell"
                    else 0
                )
                payload = _with_cost(payload | {"gross_realized_pnl": str(gross)}, cost)
            elif kind not in {"unresolved", "cancelled", "rejected"}:
                raise ValueError("unknown pilot event")
            await self._write(db, signal_id, kind, now, payload)

    async def record_unresolved_observation(
        self, signal_id: str, now: datetime, payload: dict[str, Any]
    ) -> Literal["initial", "retry", "unconfirmed", "skip"]:
        """Append changed evidence and reserve a notification under the writer lock."""
        _stamp(now)
        async with self._transaction() as db:
            group = group_order_events(await self._read(db), include_notices=True).get(
                signal_id
            )
            if not group:
                raise PilotJournalBlocked("signal has no durable claim")
            if any(event.kind in _TERMINAL for event in group):
                return "skip"

            reason = payload["reason"]
            history = [
                event
                for event in group
                if event.kind == "unresolved" and event.payload.get("reason") == reason
            ]
            notice = next(
                (event for event in reversed(history) if _is_notice_event(event)), None
            )
            notice_state = (
                notice.payload["notice_state"] if notice is not None else None
            )
            pending = notice_state not in {None, "delivered", "retry_delivered"}
            if now < group[-1].at:
                # A writer recorded a newer observation or reservation while we waited.
                return "unconfirmed" if pending else "skip"

            latest = next(
                event for event in reversed(group) if not _is_notice_event(event)
            )
            previous_payload = {
                key: value
                for key, value in latest.payload.items()
                if key != "notice_delivered"
            }
            if latest.kind != "unresolved" or previous_payload != payload:
                await self._write(db, signal_id, "unresolved", now, payload)
            if not history:
                await self._write(
                    db,
                    signal_id,
                    "unresolved",
                    now,
                    {"reason": reason, "notice_state": "initial_reserved"},
                )
                return "initial"
            if (
                notice is not None
                and notice_state in {"initial_reserved", "failed"}
                and now - notice.at >= _UNRESOLVED_NOTICE_RETRY_DELAY
            ):
                await self._write(
                    db,
                    signal_id,
                    "unresolved",
                    now,
                    {"reason": reason, "notice_state": "retry_reserved"},
                )
                return "retry"
            return "unconfirmed" if pending else "skip"

    async def record_unresolved_notice_result(
        self,
        signal_id: str,
        now: datetime,
        *,
        reason: str,
        attempt: Literal["initial", "retry"],
        delivered: bool,
    ) -> None:
        """Record a delivery result only while its reservation is current."""
        _stamp(now)
        async with self._transaction() as db:
            group = group_order_events(await self._read(db), include_notices=True).get(
                signal_id
            )
            if not group or any(event.kind in _TERMINAL for event in group):
                return
            notice = next(
                (
                    event
                    for event in reversed(group)
                    if _is_notice_event(event) and event.payload.get("reason") == reason
                ),
                None,
            )
            if (
                notice is None
                or notice.payload["notice_state"] != f"{attempt}_reserved"
            ):
                return
            state = "delivered" if delivered else "failed"
            if attempt == "retry":
                state = f"retry_{state}"
            await self._write(
                db,
                signal_id,
                "unresolved",
                max(now, group[-1].at),
                {"reason": reason, "notice_state": state},
            )

    async def resolve_unaccepted_claim(
        self,
        signal_id: str,
        now: datetime,
        *,
        decision_ref: str,
        actor: str,
        reason: str,
    ) -> dict[str, Any]:
        """Append the one allowlisted attested ``rejected`` (zero fill) event.

        The whole judgement runs under the journal writer lock, so a second
        commit is a no-op and a concurrent write cannot slip between the read
        and the append. Refusals raise :class:`AttestedResolveRefused`.
        """
        _stamp(now)
        if not isinstance(actor, str) or not actor.strip():
            raise ValueError("P2 attested resolve requires a non-empty actor")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("P2 attested resolve requires a non-empty reason")
        async with self._transaction() as db:
            events = await self._read(db)
            outcome = evaluate_resolve(
                events, signal_id=signal_id, decision_ref=decision_ref
            )
            if outcome == ALREADY_RESOLVED:
                return {
                    "status": ALREADY_RESOLVED,
                    "signal_id": signal_id,
                    "decision_ref": decision_ref,
                }
            if outcome != RESOLVED:
                raise PilotJournalBlocked("attested resolve outcome is unknown")
            await self._write(
                db,
                signal_id,
                "rejected",
                now,
                {
                    "reason": reason,
                    "decision_ref": decision_ref,
                    "actor": actor,
                    "terminal_source": ATTESTED_TERMINAL_SOURCE,
                    "venue": "NXT",
                    "zero_fill": True,
                },
            )
            return {
                "status": RESOLVED,
                "signal_id": signal_id,
                "decision_ref": decision_ref,
                "actor": actor,
                "reason": reason,
                "zero_fill": True,
            }
