"""Manual, foreground KIS live NXT P2 execution measurement."""

import asyncio
import os
import re
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from typing import Any, Literal

from app.services import kis_live_p2_adapter as broker
from app.services import kis_p2_active
from app.services.kis_live_p2_dispatch import GATE
from app.services.kis_live_p2_evidence import KST, Session, session_deadlines
from app.services.kis_live_p2_journal import (
    PilotEvent,
    PilotJournal,
    PilotJournalBlocked,
    group_order_events,
)
from app.services.kis_live_p2_recovery import recover_leg

SYMBOLS = ("005930", "000270")
PRICE_CAP = 300_000
ENDS = date(2026, 12, 31)
_POLL_SECONDS = 10
_MAX_BOOK_AGE = timedelta(seconds=5)


def _now() -> datetime:
    return datetime.now(KST)


def _book_price(
    book: dict[str, Any], now: datetime, level: Literal["bid", "ask"]
) -> int:
    provider_time = book.get("provider_time")
    if not isinstance(provider_time, str) or not re.fullmatch(
        r"[0-9]{6}", provider_time
    ):
        raise ValueError("NXT book requires a provider clock")
    local = now.astimezone(KST)
    if book.get("provider_date") not in (None, "", local.strftime("%Y%m%d")):
        raise ValueError("NXT book is from a different trading day")
    sent = datetime.strptime(provider_time, "%H%M%S").time()
    age = local - datetime.combine(local.date(), sent, tzinfo=KST)
    if not timedelta(0) <= age <= _MAX_BOOK_AGE:
        raise ValueError("NXT book is stale")
    levels = []
    for field in ("bid", "ask", "bid_size", "ask_size"):
        value = book.get(field)
        if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,12}", value):
            raise ValueError("NXT book lacks a usable top level")
        levels.append(int(value))
    bid, ask, bid_size, ask_size = levels
    if not 0 < bid <= ask <= PRICE_CAP or min(bid_size, ask_size) < 1:
        raise ValueError("NXT book is crossed, empty, or above the price cap")
    return bid if level == "bid" else ask


def _reference_price(book: dict[str, Any]) -> float | None:
    """Last NXT trade from the pilot book, used as the order preview's price
    reference so the runner does not pay a duplicate quote fetch."""
    raw = book.get("last_trade")
    try:
        value = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _open_entry(events: tuple[PilotEvent, ...]) -> tuple[PilotEvent, PilotEvent] | None:
    claims = {event.signal_id: event for event in events if event.kind == "claim"}
    fills = {event.signal_id: event for event in events if event.kind == "filled"}
    exited = {
        claims[key].payload["entry_signal_id"]
        for key, fill in fills.items()
        if fill.payload["side"] == "sell"
    }
    open_entries = [
        (claims[key], fill)
        for key, fill in fills.items()
        if fill.payload["side"] == "buy" and key not in exited
    ]
    if len(open_entries) > 1:
        raise PilotJournalBlocked("multiple pilot positions require investigation")
    return open_entries[0] if open_entries else None


async def _refresh_recorded_costs(
    journal: PilotJournal, events: tuple[PilotEvent, ...], now: datetime
) -> bool:
    claims = {event.signal_id: event for event in events if event.kind == "claim"}
    last_costs = {
        event.signal_id: event
        for event in events
        if event.kind in {"filled", "cost_update"}
    }
    changed = False
    for fill in events:
        if fill.kind != "filled":
            continue
        claim = claims[fill.signal_id]
        if claim.at.date() != now.astimezone(KST).date():
            continue
        details = await broker.recorded_fill_details(
            symbol=claim.payload["symbol"],
            side=claim.payload["side"],
            order_no=fill.payload["order_no"],
            claimed_at=claim.at,
            fill_price=fill.payload["fill_price"],
        )
        previous = last_costs[fill.signal_id].payload
        if any(previous.get(key) != value for key, value in details.items()):
            await journal.append(fill.signal_id, "cost_update", now, details)
            changed = True
    return changed


async def run_once(
    journal: PilotJournal,
    *,
    session: Session,
    symbol: str,
    confirm: bool = False,
    clock: Callable[[], datetime] = _now,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> dict[str, Any]:
    if symbol not in SYMBOLS:
        raise ValueError("symbol is outside the registered P2 schedule")
    run_start = clock().astimezone(KST)
    deadlines = session_deadlines(session, run_start)
    marketable = (run_start.date().toordinal() + SYMBOLS.index(symbol)) % 2 == 0
    if not confirm:
        return {
            "mode": "dry_run",
            "symbol": symbol,
            "session": session,
            "venue": "NXT",
            "entry": "best_ask" if marketable else "best_bid",
            "quantity": 1,
            "new_order_cutoff": deadlines.new_order_cutoff.isoformat(),
            "cancel_cutoff": deadlines.cancel_cutoff.isoformat(),
            "krx_after_market": "unsupported_by_documented_api",
        }
    if os.environ.get(GATE) != "true":
        raise PermissionError("P2 live gate must be exactly true")
    if (len(SYMBOLS), PRICE_CAP, ENDS) != (2, 300_000, date(2026, 12, 31)):
        raise RuntimeError("unexpected P2 locked limits")

    account_ref = broker.configured_account_reference()
    expected_session = "nxt_premarket" if session == "nxt_pre" else "nxt_after"
    while True:
        # hk 7436: collectors sharing the KIS app key pace themselves while
        # this flag is fresh (TTL refreshed each iteration).
        await kis_p2_active.mark_pilot_active()
        snapshot = await journal.snapshot(clock())
        if any(
            event.kind == "claim" and event.payload.get("account_ref") != account_ref
            for event in snapshot.events
        ):
            return {"status": "account_binding_mismatch"}
        if snapshot.pending:
            signal = snapshot.pending[0]
            events = group_order_events(snapshot.events)[signal]
            status = await recover_leg(
                journal, events, clock, confirm=True, account_ref=account_ref
            )
            if status in {"open", "cancel_sent_pending_readback"}:
                await sleep(_POLL_SECONDS)
                continue
            if status.startswith("unresolved"):
                claimed = events[0]
                close = session_deadlines(claimed.payload["session"], claimed.at).closes
                remaining = (close - clock()).total_seconds()
                if remaining > 0:
                    await sleep(min(remaining + 1, _POLL_SECONDS))
                    continue
            if status == "filled" and events[0].payload["side"] == "buy":
                continue
            return {"status": status, "signal_id": signal}

        if await _refresh_recorded_costs(journal, snapshot.events, clock()):
            snapshot = await journal.snapshot(clock())
        side: Literal["buy", "sell"] = "buy"
        entry_id = None
        entry_price = None
        entry = _open_entry(snapshot.events)
        if entry is not None:
            claim, fill = entry
            symbol = claim.payload["symbol"]
            side = "sell"
            entry_id = claim.signal_id
            entry_price = fill.payload["fill_price"]
        now = clock().astimezone(KST)
        if (
            snapshot.killed
            or snapshot.daily_loss_limit_reached
            or now.date() > ENDS
            or not deadlines.opens <= now < deadlines.new_order_cutoff
            or await broker.active_session(now) != expected_session
        ):
            return {"status": "new_order_blocked", "open_position": entry_id}
        signal = f"p2-{now:%Y%m%d}-{session}-{symbol}-{side}"
        if any(
            event.kind == "claim" and event.signal_id == signal
            for event in snapshot.events
        ):
            return {"status": "schedule_already_claimed", "signal_id": signal}
        if not await broker.nxt_eligible(symbol, now):
            return {"status": "nxt_ineligible", "signal_id": signal}
        level: Literal["bid", "ask"] = "ask" if side == "buy" and marketable else "bid"
        book = await broker.nxt_book(symbol)
        price = _book_price(book, clock(), level)
        claimed = False

        async def claim_send(
            symbol: str = symbol,
            side: Literal["buy", "sell"] = side,
            price: int = price,
            level: Literal["bid", "ask"] = level,
            signal: str = signal,
            entry_id: str | None = entry_id,
            entry_price: int | None = entry_price,
        ) -> None:
            nonlocal claimed
            if await broker.active_session(clock()) != expected_session:
                raise PermissionError("P2 session changed before dispatch")
            if not await broker.nxt_eligible(symbol, clock()):
                raise PermissionError("P2 eligibility changed before dispatch")
            final_book = await broker.nxt_book(symbol)
            send_time = clock()
            if (
                not deadlines.opens <= send_time < deadlines.new_order_cutoff
                or _book_price(final_book, send_time, level) != price
            ):
                raise PermissionError("P2 book or order window changed before dispatch")
            if claimed:
                # Bounded resubmit after a proven-not-created gateway
                # rejection: freshness and cutoff are re-verified above, the
                # journal claim is not duplicated — but the re-armed send
                # time is recorded so recovery can bound every possible
                # broker acceptance for this leg.
                await journal.append(
                    signal, "send_attempt", send_time, {"resubmit": True}
                )
                return
            await journal.claim(
                signal,
                send_time,
                {
                    "symbol": symbol,
                    "account_ref": account_ref,
                    "side": side,
                    "price": price,
                    "quantity": 1,
                    "session": session,
                    "venue": "NXT",
                    "book": final_book,
                    "entry_signal_id": entry_id,
                    "entry_price": entry_price,
                },
            )
            claimed = True
            after_claim = clock()
            try:
                fresh = _book_price(final_book, after_claim, level) == price
            except ValueError:
                fresh = False
            if after_claim >= deadlines.new_order_cutoff or not fresh:
                await journal.append(
                    signal, "rejected", after_claim, {"reason": "claim_wait_expired"}
                )
                raise PermissionError("P2 claim waited past the send deadline")

        try:
            result = await broker.submit(
                signal_id=signal,
                symbol=symbol,
                side=side,
                account_ref=account_ref,
                price=price,
                confirm=confirm,
                before_send=claim_send,
                current_price=_reference_price(book),
            )
        except Exception:
            if not claimed:
                raise
            result = {}
        if not claimed:
            if (
                marketable
                and side == "buy"
                and result.get("reason") == "blocked_by_buy_ceiling"
            ):
                await journal.observe_buy_ceiling(
                    signal,
                    clock(),
                    {
                        "symbol": symbol,
                        "session": session,
                        "venue": "NXT",
                        "book": book,
                        "last_trade": book.get("last_trade"),
                        "reason": "blocked_by_buy_ceiling",
                        "ceiling_reference": result.get("ceiling_reference"),
                    },
                )
                return {"status": "blocked_by_buy_ceiling", "signal_id": signal}
            return {"status": "existing_kis_guard_blocked", "signal_id": signal}
        if result.get("proven_not_created") is True:
            await journal.append(
                signal, "rejected", clock(), {"reason": "broker_proved_no_order"}
            )
            return {"status": "rejected", "signal_id": signal}
        odno = result.get("order_id")
        branch = result.get("krx_fwdg_ord_orgno")
        if (
            result.get("confirmed_accepted") is True
            and result.get("broker_status") == "accepted"
            and isinstance(odno, str)
            and re.fullmatch(r"[0-9]+", odno)
            and odno.strip("0")
            and isinstance(branch, str)
            and re.fullmatch(r"[0-9]+", branch)
        ):
            await journal.append(
                signal,
                "ack",
                clock(),
                {
                    "order_no": odno,
                    "branch_no": branch,
                    "source": "submit_ack",
                    "order_time": result.get("order_time"),
                    "ledger_id": result.get("ledger_id"),
                },
            )
