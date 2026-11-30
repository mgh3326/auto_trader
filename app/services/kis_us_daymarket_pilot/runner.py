"""Manual, foreground KIS US day-market pilot P6 (hk 7422).

One ``run_once`` round: buy one share at the best bid (limit), and if filled
sell that share at the best ask (limit) under the unchanged loss-sell guard.
Every unfilled order is cancelled before the day-market window closes. A
filled entry that cannot be exited is not carried silently: it is recorded as
a ``position_report`` and returned as ``position_carried``.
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
    KisDaymarketBroker,
    PilotBroker,
)
from app.services.kis_us_daymarket_pilot.journal import (
    PilotEvent,
    PilotJournal,
    PilotJournalBlocked,
    PilotSnapshot,
    group_order_events,
)
from app.services.kis_us_daymarket_pilot.limits import (
    DECISION_KEY,
    ENDS,
    GATE,
    PRICE_CAP_USD,
    QUANTITY,
    SYMBOLS,
    assert_limits_locked,
)
from app.services.kis_us_daymarket_pilot.session import (
    KST,
    DayMarketWindow,
    current_window,
)
from app.services.pilot_safety.alerts import alert

logger = logging.getLogger(__name__)

POLL_SECONDS = 10
_WAITABLE_EXIT_BLOCKS = frozenset(
    {"blocked_by_loss_sell_guard", "exit_below_entry", "exit_book_unusable"}
)
WindowLoader = Callable[[datetime], Awaitable[DayMarketWindow | None]]
_FILL_TERMINAL = frozenset({"filled"})
_NO_FILL_TERMINAL = frozenset({"cancelled", "expired", "rejected"})


def _now() -> datetime:
    return datetime.now(KST)


def usable_book(
    book: DaytimeBook, *, enforce_price_cap: bool = True
) -> tuple[Decimal, Decimal]:
    """Return (bid, ask) of a sane top of book or raise ValueError."""
    if (
        not 0 < book.bid <= book.ask
        or min(book.bid_size, book.ask_size) < 1
        or (enforce_price_cap and book.ask > PRICE_CAP_USD)
    ):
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
    position = snapshot.open_position
    view: dict[str, Any] = {
        "decision": DECISION_KEY,
        "killed": snapshot.killed,
        "pending": list(snapshot.pending),
        "unresolved": list(snapshot.unresolved),
        "orders_today": snapshot.orders_today,
        "net_realized_today_usd": str(snapshot.net_realized_today),
        "daily_loss_limit_reached": snapshot.daily_loss_limit_reached,
        "open_position": None
        if position is None
        else {
            "signal_id": position.signal_id,
            "symbol": position.symbol,
            "entry_price": str(position.entry_price),
        },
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
    ) -> None:
        self.journal = journal
        self.broker = broker
        self.clock = clock
        self.sleep = sleep
        self.window = window
        self.account_ref = account_ref
        self.reported_positions: set[str] = set()

    async def recover(self, events: list[PilotEvent]) -> str:
        """Advance one pending order with broker evidence only."""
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
        if state is not None and state.status in _FILL_TERMINAL:
            if state.fill_price is None or state.filled_qty != QUANTITY:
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
        # An entry is cancelled early enough that a fill still leaves time to
        # send its exit; an exit is cancelled before the window closes.
        cutoff = (
            self.window.entry_cancel_cutoff
            if order["side"] == "buy"
            else self.window.cancel_cutoff
        )
        if now >= cutoff and "cancel_claim" not in kinds:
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

        attempt = await self.broker.cancel(
            order_no=order_no,
            symbol=order["symbol"],
            exchange=order["exchange"],
            before_send=before_send,
        )
        if not claimed:
            return "cancel_blocked"
        if attempt.status == "accepted" and attempt.result is not None:
            await self.journal.append(
                claim.signal_id,
                "cancel_ack",
                self.clock(),
                {"cancel_order_no": attempt.result.order_no},
            )
            return "cancel_sent"
        # A refused or unknown cancel leaves the order open; evidence decides.
        logger.warning("P6 cancel not confirmed: %s", attempt.status)
        return "cancel_unconfirmed"

    async def report_position(self, snapshot: PilotSnapshot, reason: str) -> None:
        position = snapshot.open_position
        if position is None or position.signal_id in self.reported_positions:
            return
        self.reported_positions.add(position.signal_id)
        await self.journal.report_position(
            position.signal_id,
            self.clock(),
            {
                "symbol": position.symbol,
                "entry_price": str(position.entry_price),
                "reason": reason,
                "quantity": QUANTITY,
            },
        )

        alert(
            "exit_refused",
            "P6 position carried",
            event_key=position.signal_id,
            fields={"symbol": position.symbol, "reason": reason},
        )

    async def place(
        self,
        snapshot: PilotSnapshot,
        side: Literal["buy", "sell"],
        symbol: str,
        exchange: str,
        price: Decimal,
        book: DaytimeBook,
    ) -> str:
        position = snapshot.open_position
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
            "quantity": QUANTITY,
            "session": "us_day_market",
            "book": _book_payload(book),
            "entry_signal_id": position.signal_id if side == "sell" else None,
            "entry_price": str(position.entry_price) if side == "sell" else None,
            "window_closes": self.window.closes.isoformat(),
        }
        claimed = False

        async def before_send() -> None:
            nonlocal claimed
            send_time = self.clock()
            open_for_side = (
                self.window.accepts_entry(send_time)
                if side == "buy"
                else self.window.accepts_new_order(send_time)
            )
            if not open_for_side:
                raise PermissionError("P6 new-order window closed before dispatch")
            if os.environ.get(GATE) != "true":
                raise PermissionError("P6 gate turned off before dispatch")
            await self.journal.claim(signal, send_time, payload)
            claimed = True

        attempt = await self.broker.submit(
            side=side,
            symbol=symbol,
            exchange=exchange,
            price=price,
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
    symbol: str,
    confirm: bool = False,
    broker: PilotBroker | None = None,
    clock: Callable[[], datetime] = _now,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    window_loader: WindowLoader = current_window,
) -> dict[str, Any]:
    assert_limits_locked()
    if symbol not in SYMBOLS:
        raise ValueError("symbol is outside the locked P6 set")
    now = clock()
    window = await window_loader(now)
    if not confirm:
        return {
            "mode": "dry_run",
            "decision": DECISION_KEY,
            "symbol": symbol,
            "quantity": QUANTITY,
            "entry": "limit_at_best_bid",
            "exit": "limit_at_best_ask",
            "window": _window_payload(window),
            "accepts_entry": window is not None and window.accepts_entry(now),
        }
    if os.environ.get(GATE) != "true":
        raise PermissionError("P6 live gate must be exactly true")
    if window is None:
        return {"status": "no_day_market_window"}
    broker = broker or KisDaymarketBroker()
    account_ref = broker.account_reference()
    state = _Round(journal, broker, clock, sleep, window, account_ref)
    entry_done = False
    global_blocked = await journal.global_kill_blocked(marks={}, usd_krw=None)

    while True:
        snapshot = await journal.snapshot(clock())
        if any(
            e.kind == "claim" and e.payload.get("account_ref") != account_ref
            for e in snapshot.events
        ):
            return {"status": "account_binding_mismatch"}
        if snapshot.pending:
            signal = snapshot.pending[0]
            group = group_order_events(snapshot.events)[signal]
            status = await state.recover(group)
            if status in {"open", "cancel_sent", "cancel_unconfirmed"}:
                await sleep(POLL_SECONDS)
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
                entry_done = True
                if status != "filled":
                    return {"status": "entry_not_filled", "signal_id": signal}
                continue
            if status == "filled":
                return {"status": "round_complete", "signal_id": signal}
            await state.report_position(
                await journal.snapshot(clock()), f"exit_{status}"
            )
            return {"status": "position_carried", "detail": f"exit_{status}"}

        position = snapshot.open_position
        now = clock()
        if position is not None:
            if snapshot.killed or not window.accepts_new_order(now):
                await state.report_position(snapshot, "exit_window_closed_or_killed")
                return {"status": "position_carried", "signal_id": position.signal_id}
            book: DaytimeBook | None = None
            ask = Decimal(0)
            try:
                book = await broker.book(position.symbol, position.exchange)
                # The cap limits entry cost. An appreciated position must still
                # be sellable above that entry cap; the sell guard remains the
                # authority for whether the exit limit is safe.
                _, ask = usable_book(book, enforce_price_cap=False)
                ask = daytime_limit_price(ask)
            except Exception as exc:  # noqa: BLE001 - an unusable exit book
                logger.warning("P6 exit book unusable: %s", type(exc).__name__)
                book = None
            if book is None:
                blocked: str | None = "exit_book_unusable"
            else:
                blocked = await _loss_sell_block(
                    broker, position.symbol, ask, book, position.entry_price
                )
            if blocked in _WAITABLE_EXIT_BLOCKS:
                # Wait for a usable, permitted best ask until the exit cutoff,
                # then report the carried share.
                await sleep(POLL_SECONDS)
                if window.accepts_new_order(clock()):
                    continue
            if blocked is not None:
                await state.report_position(snapshot, blocked)
                return {
                    "status": "position_carried",
                    "detail": blocked,
                    "signal_id": position.signal_id,
                }
            try:
                result = await state.place(
                    snapshot, "sell", position.symbol, position.exchange, ask, book
                )
            except PilotJournalBlocked as exc:
                await state.report_position(snapshot, "exit_claim_blocked")
                return {"status": "position_carried", "detail": str(exc)}
            if result.endswith("_not_sent") or result.endswith("_rejected"):
                await state.report_position(snapshot, f"exit_{result}")
                return {"status": "position_carried", "detail": result}
            continue

        if entry_done:
            return {"status": "round_complete"}
        if (
            global_blocked
            or snapshot.killed
            or snapshot.daily_loss_limit_reached
            or now.astimezone(KST).date() > ENDS
            or not window.accepts_entry(now)
        ):
            return {"status": "new_order_blocked"}
        try:
            held = await broker.held_quantity(symbol)
        except Exception as exc:  # noqa: BLE001 - unknown holdings refuse entry
            return {"status": "holdings_unreadable", "error_type": type(exc).__name__}
        if held != 0:
            # The loss-sell guard reads the account-wide average; entering only
            # from zero keeps that average equal to the pilot's entry price.
            return {"status": "symbol_already_held"}
        exchange = await broker.exchange(symbol)
        book = await broker.book(symbol, exchange)
        bid, _ = usable_book(book)
        bid = daytime_limit_price(bid)
        usd = await broker.usd_orderable()
        if usd is None or usd < bid:
            return {"status": "insufficient_usd_orderable"}
        try:
            result = await state.place(snapshot, "buy", symbol, exchange, bid, book)
        except PilotJournalBlocked as exc:
            return {"status": "new_order_blocked", "detail": str(exc)}
        if result != "buy_accepted":
            return {"status": result}
        entry_done = True


async def _loss_sell_block(
    broker: PilotBroker,
    symbol: str,
    price: Decimal,
    book: DaytimeBook,
    entry_price: Decimal,
) -> str | None:
    """Allow a loss only when the journal's share accounts for the holding."""
    from app.mcp_server.tooling.order_validation import (
        SELL_MARKETABLE_MAX_DISCOUNT,
        evaluate_sell_price_guards,
    )

    current = book.last if book.last is not None and book.last > 0 else book.bid
    if price < entry_price:
        try:
            held = await broker.held_quantity(symbol)
            average = await broker.average_price(symbol)
        except Exception:  # noqa: BLE001 - unproven holdings refuse the exit
            return "exit_below_entry"
        if held != QUANTITY or average != entry_price:
            return "exit_below_entry"
        if float(price) < float(current) * (1.0 - SELL_MARKETABLE_MAX_DISCOUNT):
            return "blocked_by_loss_sell_guard"
        return None

    average = await broker.average_price(symbol)
    if average is None:
        return "loss_guard_average_unknown"
    message = evaluate_sell_price_guards(
        price=float(price),
        current_price=float(current),
        avg_price=float(average),
        defensive_trim_ctx=None,
        scalping_exit_ctx=None,
    )
    return "blocked_by_loss_sell_guard" if message is not None else None


__all__ = ["readiness", "run_once", "status_view", "usable_book"]
