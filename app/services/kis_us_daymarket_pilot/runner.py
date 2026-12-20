"""Manual, foreground KIS US day-market pilot P6 (hk 7422, hk 7561).

One ``run_once --symbol S`` round: buy floor(1,500 USD / bid) whole shares of S
at the best bid (limit), and if filled sell exactly that journaled quantity at
the best ask (limit) under the unchanged loss-sell guard (hk 8217). An account
that already holds S may be added to; the exit never sells the account's own
shares and a guard-held exit is recorded, not forced. Every unfilled order is cancelled before the day-market
window closes. A filled entry that cannot be exited is not carried silently:
it is recorded as a ``position_report`` and returned as ``position_carried``.

A run manages only S's own position (hk 7561). Another symbol's carried share
is listed in ``other_open_positions`` and left to that symbol's run; it never
makes this run wait. When S has no position, S's entry is evaluated inside
every cap, and a refused entry is recorded in
``review.kis_us_daymarket_pilot_entry_blocks``
with a closed ``reason`` that is also returned.
"""

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from app.services.brokers.kis.overseas_daytime import DaytimeBook, daytime_limit_price
from app.services.kis_us_daymarket_pilot.broker import (
    ExitCheckUnavailable,
    KisDaymarketBroker,
    PilotBroker,
)
from app.services.kis_us_daymarket_pilot.journal import (
    OpenPosition,
    PilotEvent,
    PilotJournal,
    PilotJournalBlocked,
    PilotSnapshot,
    group_order_events,
)
from app.services.kis_us_daymarket_pilot.limits import (
    CANCEL_MARGIN,
    DECISION_KEY,
    ENDS,
    ENTRY_CANCEL_MARGIN,
    GATE,
    ORDER_NOTIONAL_USD,
    PRICE_CAP_USD,
    SYMBOLS,
    assert_limits_locked,
    order_quantity,
)
from app.services.kis_us_daymarket_pilot.session import (
    KST,
    DayMarketWindow,
    current_window,
)
from app.services.pilot_safety.alerts import alert
from app.services.pilot_safety.level_plan_pick import (
    PlanLoader,
    load_newest_live_plan,
    select_level_plan,
)

logger = logging.getLogger(__name__)

QUANTITY_RULE = f"floor({ORDER_NOTIONAL_USD} USD / limit price) whole shares"
POLL_SECONDS = 10
_WAITABLE_EXIT_BLOCKS = frozenset(
    {"blocked_by_loss_sell_guard", "exit_below_entry", "exit_book_unusable"}
)
WindowLoader = Callable[[datetime], Awaitable[DayMarketWindow | None]]
# The level plan market P6 selects its entry symbol from (hk 8213).
P6_PLAN_MARKET = "us_day"
_FILL_TERMINAL = frozenset({"filled"})
_TERMINAL_KINDS = frozenset({"filled", "cancelled", "rejected"})
_NO_FILL_TERMINAL = frozenset({"cancelled", "expired", "rejected"})


def _now() -> datetime:
    return datetime.now(KST)


def book_problem(book: DaytimeBook, *, enforce_price_cap: bool = True) -> str | None:
    """Closed reason a top of book is unusable, or None when it is usable."""
    if not 0 < book.bid <= book.ask or min(book.bid_size, book.ask_size) < 1:
        return "book_crossed_or_empty"
    if enforce_price_cap and book.ask > PRICE_CAP_USD:
        return "price_above_cap"
    return None


def usable_book(
    book: DaytimeBook, *, enforce_price_cap: bool = True
) -> tuple[Decimal, Decimal]:
    """Return (bid, ask) of a sane top of book or raise ValueError."""
    if book_problem(book, enforce_price_cap=enforce_price_cap) is not None:
        raise ValueError("day-market book is crossed, empty, or above the price cap")
    return book.bid, book.ask


def _book_payload(book: DaytimeBook) -> dict[str, Any]:
    return {
        "bid": str(book.bid),
        "ask": str(book.ask),
        "bid_size": book.bid_size,
        "ask_size": book.ask_size,
        "last": str(book.last) if book.last is not None else None,
        "provider_date": book.provider_date,
        # [unverified] the time zone of the provider quote clock.
        "provider_time": book.provider_time,
    }


def _window_payload(window: DayMarketWindow | None) -> dict[str, Any] | None:
    if window is None:
        return None
    return {
        "opens": window.opens.isoformat(),
        "closes": window.closes.isoformat(),
        "new_order_cutoff": window.new_order_cutoff.isoformat(),
        "entry_cutoff": window.entry_cutoff.isoformat(),
        "entry_cancel_cutoff": window.entry_cancel_cutoff.isoformat(),
        "cancel_cutoff": window.cancel_cutoff.isoformat(),
    }


def status_view(snapshot: PilotSnapshot, *, events: bool = False) -> dict[str, Any]:
    view: dict[str, Any] = {
        "decision": DECISION_KEY,
        "killed": snapshot.killed,
        "pending": list(snapshot.pending),
        "unresolved": list(snapshot.unresolved),
        "orders_today": snapshot.orders_today,
        "net_realized_today_usd": str(snapshot.net_realized_today),
        "daily_loss_limit_reached": snapshot.daily_loss_limit_reached,
        "open_positions": [
            {
                "signal_id": position.signal_id,
                "symbol": position.symbol,
                "entry_price": str(position.entry_price),
            }
            for position in snapshot.open_positions
        ],
    }
    if events:
        view["events"] = [
            {
                "signal_id": item.signal_id,
                "kind": item.kind,
                "at": item.at.isoformat(),
                "payload": item.payload,
            }
            for item in snapshot.events
        ]
    return view


async def readiness(
    broker: PilotBroker,
    *,
    clock: Callable[[], datetime] = _now,
    window_loader: WindowLoader = current_window,
) -> dict[str, Any]:
    """Reads only: account reference, USD orderable cash, window and quotes."""
    assert_limits_locked()
    now = clock()
    window = await window_loader(now)
    report: dict[str, Any] = {
        "decision": DECISION_KEY,
        "gate_enabled": os.environ.get(GATE) == "true",
        "account_ref_present": len(broker.account_reference()) == 64,
        "window": _window_payload(window),
        "in_window": window is not None and window.contains(now),
        "accepts_entry": window is not None and window.accepts_entry(now),
        "usd_orderable": None,
        "quotes": {},
    }
    usd = await broker.usd_orderable()
    report["usd_orderable"] = str(usd) if usd is not None else None
    for symbol in SYMBOLS:
        try:
            exchange = await broker.exchange(symbol)
            book = await broker.book(symbol, exchange)
            usable_book(book)
            report["quotes"][symbol] = {"exchange": exchange} | _book_payload(book)
        except Exception as exc:  # noqa: BLE001 - readiness reports, never acts
            report["quotes"][symbol] = {"error_type": type(exc).__name__}
    return report


class _Round:
    """State of one foreground ``run_once`` invocation."""

    def __init__(
        self,
        journal: PilotJournal,
        broker: PilotBroker,
        clock: Callable[[], datetime],
        sleep: Callable[[float], Awaitable[None]],
        window: DayMarketWindow,
        account_ref: str,
        plan_tag: dict[str, Any] | None = None,
    ) -> None:
        self.journal = journal
        self.broker = broker
        self.clock = clock
        self.sleep = sleep
        self.window = window
        self.account_ref = account_ref
        # hk 8213: provenance of a level plan id; merged into buy claims only.
        self.plan_tag: dict[str, Any] = dict(plan_tag or {})
        self.reported_positions: set[str] = set()
        # Symbols other than the requested one with an open pilot position.
        self.other_open_positions: list[str] = []
        # Closed reason a claim was refused inside ``before_send``.
        self.refusal: str | None = None
        # The last order of the requested symbol this run placed or recovered.
        self.own_signal: str | None = None

    def cancel_deadline(self, side: str) -> datetime:
        # An entry is cancelled early enough that a fill still leaves time to
        # send its exit; an exit is cancelled before the window closes.
        return (
            self.window.entry_cancel_cutoff
            if side == "buy"
            else self.window.cancel_cutoff
        )

    async def recover(
        self, events: list[PilotEvent], *, may_cancel: bool = True
    ) -> str:
        """Advance one pending order with broker evidence only.

        ``may_cancel=False`` (another symbol's order) records terminal evidence
        but never sends a cancel; the owning symbol's run does that.
        """
        claim = events[0]
        signal = claim.signal_id
        order = claim.payload
        kinds = {event.kind for event in events}
        ack = next((e for e in events if e.kind == "ack"), None)
        if ack is None:
            return await self._match_lost_ack(claim)
        order_no = ack.payload["order_no"]
        try:
            state = await self.broker.order_state(
                order_no=order_no,
                symbol=order["symbol"],
                branch_no=ack.payload.get("branch_no"),
                claimed_at=claim.at,
                side=order["side"],
                quantity=order["quantity"],
                price=Decimal(order["price"]),
            )
        except Exception as exc:  # noqa: BLE001 - unreadable evidence stays open
            logger.warning("P6 order evidence unreadable: %s", type(exc).__name__)
            state = None
        now = self.clock()
        if state is not None and state.status == "partial_fill":
            if state.remaining_qty != 0 or not 0 < state.filled_qty < order["quantity"]:
                return "unresolved_fill_evidence"
            await self.journal.report_position_once(
                signal,
                now,
                {
                    "symbol": order["symbol"],
                    "reason": "partial_fill_unresolved",
                    "filled_quantity": state.filled_qty,
                    "order_quantity": order["quantity"],
                },
            )
            return "unresolved_partial_fill"
        if state is not None and state.status in _FILL_TERMINAL:
            if state.fill_price is None or state.filled_qty != order["quantity"]:
                return "unresolved_fill_evidence"
            await self.journal.append(
                signal,
                "filled",
                now,
                {
                    "fill_price": str(state.fill_price),
                    "filled_qty": state.filled_qty,
                    "source": "inquire_daily_order_overseas",
                    "broker_status": state.status,
                },
            )
            alert("fill", "P6 fill committed", event_key=signal)
            return "filled"
        if (
            state is not None
            and state.status in _NO_FILL_TERMINAL
            and state.filled_qty == 0
            and state.remaining_qty == 0
        ):
            kind = "rejected" if state.status == "rejected" else "cancelled"
            await self.journal.append(
                signal, kind, now, {"broker_status": state.status}
            )
            return kind
        cutoff = self.cancel_deadline(order["side"])
        if may_cancel and now >= cutoff and "cancel_claim" not in kinds:
            return await self._cancel(claim, order_no)
        if now >= self.window.closes:
            return "unresolved_after_close"
        return "open"

    async def _match_lost_ack(self, claim: PilotEvent) -> str:
        """An unknown send is never re-sent; the order stays pending.

        Its broker order number is unknown, so the pilot cannot prove the
        order's fate. It blocks every new claim until an operator resolves it
        with broker evidence outside this runner.
        """
        return "unresolved_send"

    async def terminal_kind(self, signal_id: str) -> str | None:
        """The durable terminal outcome of ``signal_id``, if one is recorded."""
        snapshot = await self.journal.snapshot(self.clock())
        group = group_order_events(snapshot.events).get(signal_id, [])
        return next((e.kind for e in group if e.kind in _TERMINAL_KINDS), None)

    async def _cancel(self, claim: PilotEvent, order_no: str) -> str:
        order = claim.payload
        claimed = False

        async def before_send() -> None:
            nonlocal claimed
            if self.clock() >= self.window.closes:
                raise PermissionError("P6 cancel window closed")
            await self.journal.append(
                claim.signal_id, "cancel_claim", self.clock(), {"order_no": order_no}
            )
            claimed = True

        try:
            attempt = await self.broker.cancel(
                order_no=order_no,
                symbol=order["symbol"],
                exchange=order["exchange"],
                quantity=order["quantity"],
                before_send=before_send,
            )
        except PilotJournalBlocked:
            # A broker that propagates the hook's refusal; the KIS broker
            # turns it into an unsent attempt. Either way nothing was sent.
            attempt = None
        if not claimed:
            # Another run may have recorded this order's terminal evidence
            # between our read and the cancel claim: apply that outcome and
            # send no cancel for a terminal order.
            return await self.terminal_kind(claim.signal_id) or "cancel_blocked"
        if attempt is not None and attempt.status == "accepted" and attempt.result:
            try:
                await self.journal.append(
                    claim.signal_id,
                    "cancel_ack",
                    self.clock(),
                    {"cancel_order_no": attempt.result.order_no},
                )
            except PilotJournalBlocked:
                # Terminal evidence landed before the cancel ACK was recorded.
                terminal = await self.terminal_kind(claim.signal_id)
                if terminal is None:
                    raise
                return terminal
            return "cancel_sent"
        # A refused or unknown cancel leaves the order open; evidence decides.
        logger.warning(
            "P6 cancel not confirmed: %s", attempt.status if attempt else "refused"
        )
        return "cancel_unconfirmed"

    async def report_position(
        self, position: OpenPosition, reason: str, **detail: Any
    ) -> None:
        if position.signal_id in self.reported_positions:
            return
        self.reported_positions.add(position.signal_id)
        await self.journal.report_position(
            position.signal_id,
            self.clock(),
            {
                "symbol": position.symbol,
                "entry_price": str(position.entry_price),
                "reason": reason,
                "quantity": position.quantity,
            }
            | detail,
        )

        alert(
            "exit_refused",
            "P6 position carried",
            event_key=position.signal_id,
            fields={"symbol": position.symbol, "reason": reason},
        )

    async def block_entry(
        self, symbol: str, status: str, reason: str, **detail: Any
    ) -> dict[str, Any]:
        """Journal and return why ``symbol``'s entry was not sent."""
        await record_entry_block(
            self.journal,
            self.clock(),
            symbol,
            reason,
            {"other_open_positions": list(self.other_open_positions)} | detail,
        )
        return {"status": status, "reason": reason} | detail

    async def place(
        self,
        snapshot: PilotSnapshot,
        side: Literal["buy", "sell"],
        symbol: str,
        exchange: str,
        price: Decimal,
        book: DaytimeBook,
        position: OpenPosition | None = None,
    ) -> str:
        if (side == "sell") != (position is not None):
            raise ValueError("a sell names its open position; a buy names none")
        # A buy follows the locked notional rule; a sell sells exactly the
        # pilot's own journaled quantity, never the account's whole holding.
        quantity = position.quantity if position is not None else order_quantity(price)
        signal = (
            f"p6-{self.clock().astimezone(KST):%Y%m%d}-{symbol}-{side}-"
            f"{snapshot.orders_today + 1:02d}"
        )
        payload = {
            "account_ref": self.account_ref,
            "symbol": symbol,
            "exchange": exchange,
            "side": side,
            "price": str(price),
            "quantity": quantity,
            "session": "us_day_market",
            "book": _book_payload(book),
            "entry_signal_id": position.signal_id if position else None,
            "entry_price": str(position.entry_price) if position else None,
            "window_closes": self.window.closes.isoformat(),
        } | (self.plan_tag if side == "buy" else {})
        claimed = False
        self.refusal = None

        async def before_send() -> None:
            nonlocal claimed
            send_time = self.clock()
            open_for_side = (
                self.window.accepts_entry(send_time)
                if side == "buy"
                else self.window.accepts_new_order(send_time)
            )
            if not open_for_side:
                self.refusal = "window_closed_at_dispatch"
                raise PermissionError("P6 new-order window closed before dispatch")
            if os.environ.get(GATE) != "true":
                self.refusal = "gate_off_at_dispatch"
                raise PermissionError("P6 gate turned off before dispatch")
            try:
                await self.journal.claim(signal, send_time, payload)
            except PilotJournalBlocked as exc:
                self.refusal = exc.code
                raise
            claimed = True
            self.own_signal = signal

        attempt = await self.broker.submit(
            side=side,
            symbol=symbol,
            exchange=exchange,
            price=price,
            quantity=quantity,
            before_send=before_send,
        )
        if not claimed:
            return f"{side}_not_sent"
        now = self.clock()
        if attempt.status == "rejected":
            await self.journal.append(
                signal,
                "rejected",
                now,
                {
                    "reason": "broker_proved_no_order",
                    "msg_cd": attempt.result.msg_cd if attempt.result else None,
                    "error_type": attempt.error_type,
                },
            )
            return f"{side}_rejected"
        if attempt.status != "accepted" or attempt.result is None:
            await self.journal.append(
                signal,
                "unresolved",
                now,
                {"reason": "send_outcome_unknown", "error_type": attempt.error_type},
            )
            return "unresolved_send"
        ledger_id = None
        ledger_error = None
        try:
            ledger_id = await self.broker.record_ledger(
                signal_id=signal,
                side=side,
                symbol=symbol,
                exchange=exchange,
                price=price,
                quantity=quantity,
                result=attempt.result,
            )
        except Exception as exc:  # noqa: BLE001 - ack must still be journaled
            ledger_error = type(exc).__name__
            logger.error("P6 live ledger write failed: %s", ledger_error)
        await self.journal.append(
            signal,
            "ack",
            self.clock(),
            {
                "order_no": attempt.result.order_no,
                "branch_no": attempt.result.branch_no,
                "order_time": attempt.result.order_time,
                "ledger_id": ledger_id,
                "ledger_error": ledger_error,
            },
        )
        return f"{side}_accepted"


async def run_once(
    journal: PilotJournal,
    *,
    symbol: str | None = None,
    level_plan_id: int | None = None,
    confirm: bool = False,
    broker: PilotBroker | None = None,
    clock: Callable[[], datetime] = _now,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    window_loader: WindowLoader = current_window,
    plan_loader: PlanLoader = load_newest_live_plan,
) -> dict[str, Any]:
    assert_limits_locked()
    if (symbol is None) == (level_plan_id is None):
        raise ValueError("pass exactly one of symbol or level_plan_id")
    if symbol is not None and symbol not in SYMBOLS:
        raise ValueError("symbol is outside the locked P6 set")
    now = clock()
    # hk 8213: a plan id only selects the entry symbol and tags the buy claim.
    # It is checked before the window (network) or any journal write.
    plan_report: dict[str, Any] = {}
    plan_tag: dict[str, Any] = {}
    if symbol is None:
        pick = await select_level_plan(
            level_plan_id,
            market=P6_PLAN_MARKET,
            pilot_symbols=SYMBOLS,
            now=now,
            loader=plan_loader,
        )
        symbol = pick.symbol
        plan_report = pick.report()
        plan_tag = pick.claim_tag()
    window = await window_loader(now)
    if not confirm:
        return {
            "mode": "dry_run",
            "decision": DECISION_KEY,
            "symbol": symbol,
            "quantity": QUANTITY_RULE,
            "entry": "limit_at_best_bid",
            "exit": "limit_at_best_ask",
            "window": _window_payload(window),
            "accepts_entry": window is not None and window.accepts_entry(now),
        } | plan_report
    if os.environ.get(GATE) != "true":
        raise PermissionError("P6 live gate must be exactly true")
    if window is None:
        # A held share only needs its exit: it is carried, not a refused entry.
        position = (await journal.snapshot(now)).position_for(symbol)
        if position is not None:
            await journal.report_position(
                position.signal_id,
                now,
                {
                    "symbol": position.symbol,
                    "entry_price": str(position.entry_price),
                    "reason": "no_day_market_window",
                    "quantity": position.quantity,
                },
            )
            return {
                "status": "position_carried",
                "detail": "no_day_market_window",
                "signal_id": position.signal_id,
            }
        # An unsupported session is its own outcome, recorded like any refusal.
        await record_entry_block(journal, now, symbol, "no_day_market_window", {})
        return {"status": "no_day_market_window", "reason": "no_day_market_window"}
    broker = broker or KisDaymarketBroker()
    account_ref = broker.account_reference()
    state = _Round(
        journal, broker, clock, sleep, window, account_ref, plan_tag=plan_tag
    )
    result = await _drive(state, symbol)
    if state.other_open_positions:
        result.setdefault("other_open_positions", list(state.other_open_positions))
    return result


async def record_entry_block(
    journal: PilotJournal,
    now: datetime,
    symbol: str,
    reason: str,
    detail: dict[str, Any],
) -> None:
    await journal.record_entry_block(
        f"p6-{now.astimezone(KST):%Y%m%d}-{symbol}-entry",
        now,
        {"symbol": symbol, "reason": reason} | detail,
    )


async def _drive(state: _Round, symbol: str) -> dict[str, Any]:
    """Manage ``symbol``'s own order and position, else evaluate its entry."""
    journal, clock = state.journal, state.clock

    while True:
        snapshot = await journal.snapshot(clock())
        if any(
            e.kind == "claim" and e.payload.get("account_ref") != state.account_ref
            for e in snapshot.events
        ):
            return {"status": "account_binding_mismatch"}
        state.other_open_positions = sorted(
            p.symbol for p in snapshot.open_positions if p.symbol != symbol
        )
        if snapshot.pending:
            signal = snapshot.pending[0]
            group = group_order_events(snapshot.events)[signal]
            order_symbol = group[0].payload["symbol"]
            if order_symbol != symbol:
                # Another symbol's order (left by an interrupted run): read its
                # evidence once, never cancel it and never wait on it. It
                # still blocks every new claim (one order at a time), so the
                # owning symbol's run must recover it before its deadline.
                status = await state.recover(group, may_cancel=False)
                if status in {"filled", "cancelled", "rejected"}:
                    continue
                return await _foreign_pending(
                    state, snapshot, symbol, signal, group, status
                )
            state.own_signal = signal
            status = await state.recover(group)
            if status in {"open", "cancel_sent", "cancel_unconfirmed"}:
                await state.sleep(POLL_SECONDS)
                continue
            if status.startswith("unresolved") or status == "cancel_blocked":
                alert(
                    "unresolved_leg",
                    "P6 leg unresolved",
                    event_key=signal,
                    fields={"reason": status},
                )
                return {"status": "unresolved", "detail": status, "signal_id": signal}
            if group[0].payload["side"] == "buy":
                if status != "filled":
                    return {"status": "entry_not_filled", "signal_id": signal}
                continue
            if status == "filled":
                return {"status": "round_complete", "signal_id": signal}
            position = (await journal.snapshot(clock())).position_for(symbol)
            if position is not None:
                await state.report_position(position, f"exit_{status}")
            return {"status": "position_carried", "detail": f"exit_{status}"}

        position = snapshot.position_for(symbol)
        now = clock()
        if position is not None:
            outcome = await _manage_exit(state, snapshot, position)
            if outcome is None:
                continue
            return outcome

        if state.own_signal is not None:
            # This run's order left pending without this run seeing its
            # outcome (another run recorded it). Its durable outcome decides;
            # a run never starts a second round.
            signal = state.own_signal
            group = group_order_events(snapshot.events).get(signal, [])
            terminal = next((e.kind for e in group if e.kind in _TERMINAL_KINDS), None)
            side = group[0].payload["side"] if group else None
            if terminal == "filled":
                # A filled buy without a position was exited; a filled sell
                # completed the round.
                return {"status": "round_complete", "signal_id": signal}
            if side == "buy":
                return {"status": "entry_not_filled", "signal_id": signal}
            return {
                "status": "unresolved",
                "detail": f"exit_{terminal}",
                "signal_id": signal,
            }
        refused = await _evaluate_entry(state, snapshot, symbol, now)
        if refused is not None:
            return refused


async def _foreign_pending(
    state: _Round,
    snapshot: PilotSnapshot,
    symbol: str,
    signal: str,
    group: list[PilotEvent],
    status: str,
) -> dict[str, Any]:
    """Hand another symbol's open order to its own run; nothing is sent."""
    claim = group[0].payload
    unresolved = status.startswith("unresolved")
    handoff: dict[str, Any] = {
        "blocking_signal_id": signal,
        "blocking_symbol": claim["symbol"],
        "blocking_side": claim["side"],
        "blocking_status": status,
        "recover_with": f"run-once --symbol {claim['symbol']} --confirm",
    } | _claim_cancel_deadline(claim, state.clock())
    position = snapshot.position_for(symbol)
    if position is not None:
        # The requested symbol only has an exit to manage; that exit waits for
        # the other order, so it is reported as carried, not as a refused entry.
        await state.report_position(position, "exit_blocked_by_pending_order")
        return {
            "status": "position_carried",
            "detail": "exit_blocked_by_pending_order",
            "signal_id": position.signal_id,
        } | handoff
    return await state.block_entry(
        symbol,
        "unresolved" if unresolved else "recovery_required",
        "unresolved_order" if unresolved else "pending_order",
        **handoff,
    )


def _claim_cancel_deadline(claim: dict[str, Any], now: datetime) -> dict[str, Any]:
    """The order's own cancel deadline, from the window it was claimed in."""
    try:
        closes = datetime.fromisoformat(claim["window_closes"])
    except (KeyError, TypeError, ValueError):
        closes = None
    if closes is None or closes.utcoffset() is None:
        return {"cancel_deadline": None, "cancel_deadline_state": "unknown"}
    margin = ENTRY_CANCEL_MARGIN if claim["side"] == "buy" else CANCEL_MARGIN
    deadline = closes - margin
    return {
        "cancel_deadline": deadline.isoformat(),
        "cancel_deadline_state": "elapsed" if now >= deadline else "pending",
    }


async def _manage_exit(
    state: _Round, snapshot: PilotSnapshot, position: OpenPosition
) -> dict[str, Any] | None:
    """One step of the requested symbol's exit; None means poll again."""
    broker, window = state.broker, state.window
    if snapshot.killed or not window.accepts_new_order(state.clock()):
        await state.report_position(position, "exit_window_closed_or_killed")
        return {"status": "position_carried", "signal_id": position.signal_id}
    book: DaytimeBook | None = None
    ask = Decimal(0)
    try:
        book = await broker.book(position.symbol, position.exchange)
        # The cap limits entry cost. An appreciated position must still be
        # sellable above that entry cap; the sell guard remains the authority
        # for whether the exit limit is safe.
        _, ask = usable_book(book, enforce_price_cap=False)
        ask = daytime_limit_price(ask)
    except Exception as exc:  # noqa: BLE001 - an unusable exit book
        logger.warning("P6 exit book unusable: %s", type(exc).__name__)
        book = None
    detail: dict[str, Any] = {}
    if book is None:
        blocked: str | None = "exit_book_unusable"
    else:
        blocked, detail = await _loss_sell_block(
            broker, position.symbol, ask, book, position.entry_price
        )
    if blocked in _WAITABLE_EXIT_BLOCKS:
        # Wait for a usable, permitted best ask until the exit cutoff, then
        # report the carried share.
        await state.sleep(POLL_SECONDS)
        if window.accepts_new_order(state.clock()):
            return None
    if blocked is not None:
        # The guard decides, never this runner: record why the exit was held.
        await state.report_position(position, blocked, **detail)
        return {
            "status": "position_carried",
            "detail": blocked,
            "signal_id": position.signal_id,
        }
    if book is None:  # unreachable: an unusable book always blocks
        return {"status": "position_carried", "detail": "exit_book_unusable"}
    try:
        result = await state.place(
            snapshot,
            "sell",
            position.symbol,
            position.exchange,
            ask,
            book,
            position=position,
        )
    except ExitCheckUnavailable as exc:
        await state.report_position(position, exc.reason, error_type=exc.error_type)
        return {
            "status": "position_carried",
            "detail": exc.reason,
            "signal_id": position.signal_id,
        }
    except (PilotJournalBlocked, PermissionError) as exc:
        reason = exc.code if isinstance(exc, PilotJournalBlocked) else state.refusal
        if reason is None:
            raise
        await state.report_position(position, reason)
        return {
            "status": "new_order_blocked",
            "reason": reason,
            "position_carried": True,
        }
    if result.endswith("_not_sent") or result.endswith("_rejected"):
        await state.report_position(position, f"exit_{result}")
        return {"status": "position_carried", "detail": result}
    return None


async def _evaluate_entry(
    state: _Round, snapshot: PilotSnapshot, symbol: str, now: datetime
) -> dict[str, Any] | None:
    """Send the requested symbol's entry or record the cap that refused it.

    Returns None after a buy was accepted (the round continues).
    """
    broker, window = state.broker, state.window
    blocked = "new_order_blocked"
    if await state.journal.global_kill_blocked():
        return await state.block_entry(symbol, blocked, "global_loss_kill")
    if snapshot.killed:
        return await state.block_entry(symbol, blocked, "killed")
    if snapshot.daily_loss_limit_reached:
        return await state.block_entry(symbol, blocked, "daily_loss_limit")
    if now.astimezone(KST).date() > ENDS:
        return await state.block_entry(symbol, blocked, "pilot_period_ended")
    if not window.accepts_entry(now):
        return await state.block_entry(symbol, blocked, "entry_window_closed")
    try:
        # The holding no longer limits the entry (hk 8217), but an unreadable
        # account still refuses it: the exit guard needs the same read.
        await broker.held_quantity(symbol)
    except Exception as exc:  # noqa: BLE001 - unknown holdings refuse entry
        return await state.block_entry(
            symbol,
            "holdings_unreadable",
            "holdings_unreadable",
            error_type=type(exc).__name__,
        )
    # hk 8217: an account that already holds the symbol may still be added to.
    # The pilot owns only the quantity its own journal proves; the loss-sell
    # guard keeps reading the account-wide average for its exit.
    try:
        exchange = await broker.exchange(symbol)
        book = await broker.book(symbol, exchange)
    except Exception as exc:  # noqa: BLE001 - no quote means no entry
        return await state.block_entry(
            symbol,
            "entry_book_unusable",
            "book_unreadable",
            error_type=type(exc).__name__,
        )
    problem = book_problem(book)
    if problem is not None:
        status = blocked if problem == "price_above_cap" else "entry_book_unusable"
        return await state.block_entry(
            symbol, status, problem, book=_book_payload(book)
        )
    bid = daytime_limit_price(book.bid)
    try:
        usd = await broker.usd_orderable()
    except Exception as exc:  # noqa: BLE001 - unreadable cash refuses entry
        return await state.block_entry(
            symbol,
            "usd_orderable_unknown",
            "usd_orderable_unreadable",
            error_type=type(exc).__name__,
        )
    if usd is None:
        return await state.block_entry(
            symbol, "usd_orderable_unknown", "usd_orderable_unknown"
        )
    quantity = order_quantity(bid)
    if usd < bid * quantity:
        return await state.block_entry(
            symbol,
            "insufficient_usd_orderable",
            "insufficient_usd",
            usd_orderable=str(usd),
            limit_price=str(bid),
            quantity=quantity,
        )
    try:
        result = await state.place(snapshot, "buy", symbol, exchange, bid, book)
    except (PilotJournalBlocked, PermissionError) as exc:
        reason = exc.code if isinstance(exc, PilotJournalBlocked) else state.refusal
        if reason is None:
            raise
        return await state.block_entry(symbol, blocked, reason)
    if result == "buy_not_sent":
        if state.refusal is not None:
            return await state.block_entry(symbol, blocked, state.refusal)
        return await state.block_entry(
            symbol, "buy_not_sent", "send_refused_before_claim"
        )
    if result != "buy_accepted":
        return {"status": result}
    return None


async def _loss_sell_block(
    broker: PilotBroker,
    symbol: str,
    price: Decimal,
    book: DaytimeBook,
    entry_price: Decimal,
) -> tuple[str | None, dict[str, Any]]:
    """Apply the unchanged limit-sell guard (avg*1.01 floor, marketable band).

    The exit is also never sent below the pilot's own entry fill, so a round
    trip cannot realize more than its two legs' costs (the daily loss bound).
    Returns the closed block reason and the evidence to record with it.
    """
    from app.mcp_server.tooling.order_validation import evaluate_sell_price_guards

    detail: dict[str, Any] = {
        "exit_price": str(price),
        "entry_price": str(entry_price),
    }
    if price < entry_price:
        return "exit_below_entry", detail

    try:
        average = await broker.average_price(symbol)
    except Exception as exc:
        return "exit_holdings_unreadable", detail | {"error_type": type(exc).__name__}
    detail["account_average"] = str(average) if average is not None else None
    if average is None:
        return "loss_guard_average_unknown", detail
    current = book.last if book.last is not None and book.last > 0 else book.bid
    message = evaluate_sell_price_guards(
        price=float(price),
        current_price=float(current),
        avg_price=float(average),
        defensive_trim_ctx=None,
        scalping_exit_ctx=None,
    )
    if message is not None:
        return "blocked_by_loss_sell_guard", detail
    return None, detail


__all__ = ["readiness", "run_once", "status_view", "usable_book"]
