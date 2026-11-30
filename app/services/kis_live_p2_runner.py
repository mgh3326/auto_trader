"""Manual, foreground KIS live NXT P2 execution measurement."""

import asyncio
import os
import re
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from app.services import kis_live_p2_adapter as broker
from app.services import kis_live_p2_toss_adapter as toss_broker
from app.services import kis_p2_active
from app.services.kis_live_p2_dispatch import GATE
from app.services.kis_live_p2_evidence import KST, Session, session_deadlines
from app.services.kis_live_p2_journal import (
    TOSS_SESSIONS,
    PilotEvent,
    PilotJournal,
    PilotJournalBlocked,
    claim_broker,
    group_order_events,
)
from app.services.kis_live_p2_limits import P2_PRICE_CAP
from app.services.kis_live_p2_recovery import recover_leg
from app.services.kis_live_p2_toss_recovery import recover_toss_leg

Broker = Literal["kis", "toss"]

SYMBOLS = (
    "005930",
    "000270",
    "000660",
    "005380",
    "012450",
    "035420",
    "042700",
    "068270",
    "105560",
    "373220",
)
PRICE_CAP = P2_PRICE_CAP
ENDS = date(2026, 12, 31)
_POLL_SECONDS = 10
_MAX_BOOK_AGE = timedelta(seconds=5)


def _now() -> datetime:
    return datetime.now(KST)


async def _usd_krw() -> Decimal | None:
    """USD/KRW for the shared loss check; ``None`` marks it unknown.

    Unknown FX fails closed inside ``pilot_safety`` whenever a USD-denominated
    component exists, so a fetch error is safe to swallow here.
    """
    try:
        from app.services.exchange_rate_service import get_usd_krw_rate

        return Decimal(str(await get_usd_krw_rate()))
    except Exception:  # noqa: BLE001 - unreadable FX fails closed downstream
        return None


def _alert(
    kind: str, summary: str, *, event_key: str, fields: dict[str, Any] | None = None
) -> None:
    """Emit an hk 7441 pilot-safety alert; fail-open, never raises."""
    try:
        from app.services.pilot_safety import alerts

        alerts.alert(kind, summary, event_key=event_key, fields=fields)
    except Exception:  # noqa: BLE001 - alerting is fail-open by contract
        pass


async def _exit_refusal(adapter: Any, symbol: str) -> str | None:
    """Verify a loss sell is covered by a separable broker holding (hk 7441).

    The pilot journal proves it bought and still holds exactly one share;
    the loss sell may send only when a broker holding read confirms the
    account actually holds that share. The KIS adapter exposes no holdings
    read today, so ``held_quantity`` absent, failing, or reporting less than
    the journal-proved share refuses the send.
    """
    held = getattr(adapter, "held_quantity", None)
    if held is None:
        return "broker_holdings_unreadable"
    try:
        quantity = await held(symbol)
    except Exception:  # noqa: BLE001 - unreadable evidence refuses the exit
        return "broker_holdings_unreadable"
    if quantity is None or quantity < 1:
        return "journal_quantity_not_held"
    return None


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
    journal: PilotJournal,
    events: tuple[PilotEvent, ...],
    now: datetime,
    broker_name: Broker = "kis",
) -> bool:
    adapter = toss_broker if broker_name == "toss" else broker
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
        if (
            claim.at.date() != now.astimezone(KST).date()
            or claim_broker(claim.payload) != broker_name
        ):
            continue
        details = await adapter.recorded_fill_details(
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
    broker_name: Broker = "kis",
) -> dict[str, Any]:
    if symbol not in SYMBOLS:
        raise ValueError("symbol is outside the registered P2 schedule")
    if broker_name not in ("kis", "toss"):
        raise ValueError("P2 broker must be kis or toss")
    run_start = clock().astimezone(KST)
    deadlines = session_deadlines(session, run_start)
    marketable = (run_start.date().toordinal() + SYMBOLS.index(symbol)) % 2 == 0
    if broker_name == "toss" and session not in TOSS_SESSIONS:
        # Toss's integrated afterMarket spans KRX and NXT, and its order request
        # has no exchange field: NXT execution cannot be guaranteed.
        return {
            "status": "session_unsupported_for_broker",
            "broker": "toss",
            "session": session,
            "reason": "toss_integrated_after_market_spans_krx_and_nxt",
        }
    if not confirm and broker_name == "toss":
        return {
            "mode": "dry_run",
            "broker": "toss",
            "route": "toss_integrated_sor",
            "symbol": symbol,
            "session": session,
            "venue": "NXT",
            "entry": "best_ask" if marketable else "best_bid",
            "quantity": 1,
            "new_order_cutoff": deadlines.new_order_cutoff.isoformat(),
            "cancel_cutoff": deadlines.cancel_cutoff.isoformat(),
            "krx_after_market": "unsupported_by_documented_api",
        }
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
    if broker_name == "toss" and os.environ.get(toss_broker.TOSS_GATE) != "true":
        raise PermissionError("P2 Toss gate must be exactly true")
    if (len(SYMBOLS), PRICE_CAP, ENDS) != (10, P2_PRICE_CAP, date(2026, 12, 31)):
        raise RuntimeError("unexpected P2 locked limits")

    adapter = toss_broker if broker_name == "toss" else broker
    account_ref = adapter.configured_account_reference()
    expected_session = "nxt_premarket" if session == "nxt_pre" else "nxt_after"
    while True:
        # hk 7436: collectors sharing the KIS app key pace themselves while
        # this flag is fresh (TTL refreshed each iteration). KIS-only —
        # a Toss window does not consume the KIS rate budget.
        if broker_name == "kis":
            await kis_p2_active.mark_pilot_active()
        snapshot = await journal.snapshot(clock())
        if any(
            event.kind == "claim"
            and claim_broker(event.payload) == broker_name
            and event.payload.get("account_ref") != account_ref
            for event in snapshot.events
        ):
            return {"status": "account_binding_mismatch"}
        if snapshot.pending:
            signal = snapshot.pending[0]
            events = group_order_events(snapshot.events)[signal]
            if claim_broker(events[0].payload) != broker_name:
                return {
                    "status": "pending_on_other_broker",
                    "signal_id": signal,
                    "broker": claim_broker(events[0].payload),
                }
            recover = recover_toss_leg if broker_name == "toss" else recover_leg
            status = await recover(
                journal, events, clock, confirm=True, account_ref=account_ref
            )
            if status == "filled":
                _alert(
                    "fill",
                    f"P2 fill committed for {signal}",
                    event_key=signal,
                    fields={"broker": broker_name},
                )
            elif status.startswith("unresolved"):
                _alert(
                    "unresolved_leg",
                    f"P2 leg unresolved for {signal}",
                    event_key=signal,
                    fields={"broker": broker_name, "detail": status},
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

        if await _refresh_recorded_costs(
            journal, snapshot.events, clock(), broker_name
        ):
            snapshot = await journal.snapshot(clock())
        side: Literal["buy", "sell"] = "buy"
        entry_id = None
        entry_price = None
        entry = _open_entry(snapshot.events)
        if entry is not None:
            claim, fill = entry
            if claim_broker(claim.payload) != broker_name:
                # An exit must leave through the account that holds the share.
                return {
                    "status": "open_position_on_other_broker",
                    "open_position": claim.signal_id,
                    "broker": claim_broker(claim.payload),
                }
            symbol = claim.payload["symbol"]
            side = "sell"
            entry_id = claim.signal_id
            entry_price = fill.payload["fill_price"]
        now = clock().astimezone(KST)
        # hk 7441: the shared global-loss kill refuses new entries once per
        # run. The pilot's own open lots are empty whenever a buy is possible
        # (single-position invariant), so no own marks are needed here; an
        # unreadable USD/KRW quote stays unknown and fails closed inside the
        # shared check. Exits (side == "sell") are never refused by it.
        usd_krw = await _usd_krw() if side == "buy" else None
        global_blocked = side == "buy" and await journal.global_kill_blocked(
            marks={}, usd_krw=usd_krw
        )
        if (
            snapshot.killed
            or snapshot.daily_loss_limit_reached
            or global_blocked
            or now.date() > ENDS
            or not deadlines.opens <= now < deadlines.new_order_cutoff
            or await adapter.active_session(now) != expected_session
        ):
            return {"status": "new_order_blocked", "open_position": entry_id}
        signal = f"p2-{now:%Y%m%d}-{session}-{symbol}-{side}"
        if any(
            event.kind == "claim" and event.signal_id == signal
            for event in snapshot.events
        ):
            return {"status": "schedule_already_claimed", "signal_id": signal}
        if not await adapter.nxt_eligible(symbol, now):
            return {"status": "nxt_ineligible", "signal_id": signal}
        level: Literal["bid", "ask"] = "ask" if side == "buy" and marketable else "bid"
        book = await adapter.nxt_book(symbol)
        price = _book_price(book, clock(), level)
        if side == "sell" and price < entry_price:
            # hk 7441 own-lot loss exit: the journal proves the pilot bought
            # and still holds one share, but the send is refused unless the
            # broker position can be separated/verified for that share.
            refusal = await _exit_refusal(adapter, symbol)
            if refusal is not None:
                _alert(
                    "exit_refused",
                    f"P2 loss sell refused for {symbol}",
                    event_key=signal,
                    fields={
                        "broker": broker_name,
                        "detail": refusal,
                        "price": price,
                        "entry_price": entry_price,
                    },
                )
                return {
                    "status": "exit_refused",
                    "detail": refusal,
                    "signal_id": signal,
                }
        claimed = False
        route: dict[str, Any] = (
            {
                "broker": "toss",
                "client_order_id": toss_broker.client_order_id(
                    signal_id=signal, symbol=symbol, side=side, price=price, at=now
                ),
            }
            if broker_name == "toss"
            else {}
        )

        async def claim_send(
            symbol: str = symbol,
            side: Literal["buy", "sell"] = side,
            price: int = price,
            level: Literal["bid", "ask"] = level,
            signal: str = signal,
            entry_id: str | None = entry_id,
            entry_price: int | None = entry_price,
            route: dict[str, Any] = route,
            usd_krw: Decimal | None = usd_krw,
        ) -> None:
            nonlocal claimed
            if await adapter.active_session(clock()) != expected_session:
                raise PermissionError("P2 session changed before dispatch")
            if not await adapter.nxt_eligible(symbol, clock()):
                raise PermissionError("P2 eligibility changed before dispatch")
            final_book = await adapter.nxt_book(symbol)
            send_time = clock()
            if (
                not deadlines.opens <= send_time < deadlines.new_order_cutoff
                or _book_price(final_book, send_time, level) != price
            ):
                raise PermissionError("P2 book or order window changed before dispatch")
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
                }
                | route,
                marks={},
                usd_krw=usd_krw,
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
            if broker_name == "toss":
                result = await toss_broker.submit(
                    signal_id=signal,
                    symbol=symbol,
                    side=side,
                    account_ref=account_ref,
                    price=price,
                    client_order_id=route["client_order_id"],
                    confirm=confirm,
                    before_send=claim_send,
                )
            else:
                result = await broker.submit(
                    signal_id=signal,
                    symbol=symbol,
                    side=side,
                    account_ref=account_ref,
                    price=price,
                    confirm=confirm,
                    before_send=claim_send,
                )
        except Exception:
            if not claimed:
                raise
            result = {}
        if not claimed and broker_name == "toss":
            return {
                "status": "existing_toss_guard_blocked",
                "signal_id": signal,
                "reason": result.get("error_code") or result.get("reason"),
            }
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
        if broker_name == "toss":
            if result.get("confirmed_accepted") is True:
                await journal.append(
                    signal,
                    "ack",
                    clock(),
                    {
                        "order_no": result["order_id"],
                        "client_order_id": route["client_order_id"],
                        "source": "submit_ack",
                        "ledger_id": result.get("ledger_id"),
                    },
                )
            continue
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
