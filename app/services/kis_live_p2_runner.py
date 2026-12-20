"""Manual, foreground KIS live NXT P2 execution measurement."""

import asyncio
import os
import re
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from typing import Any, Literal

from app.services import kis_live_p2_adapter as broker
from app.services import kis_live_p2_toss_adapter as toss_broker
from app.services import kis_p2_active
from app.services.kis_live_p2_dispatch import GATE
from app.services.kis_live_p2_evidence import KST, Session, session_deadlines
from app.services.kis_live_p2_journal import (
    P2_RUNNER_ORIGIN,
    TOSS_SESSIONS,
    PilotEvent,
    PilotJournal,
    PilotJournalBlocked,
    claim_broker,
    claim_origin,
    group_order_events,
    payload_quantity,
)
from app.services.kis_live_p2_limits import (
    P2_ENDS,
    P2_ORDER_NOTIONAL_KRW,
    P2_PRICE_CAP,
    P2_SYMBOLS,
    p2_order_quantity,
)
from app.services.kis_live_p2_recovery import recover_leg
from app.services.kis_live_p2_toss_recovery import recover_toss_leg
from app.services.pilot_safety.level_plan_pick import (
    PlanLoader,
    load_newest_live_plan,
    select_level_plan,
)

Broker = Literal["kis", "toss"]
# The level plan market P2 selects its entry symbol from (hk 8213).
P2_PLAN_MARKET = "kr_nxt"

SYMBOLS = P2_SYMBOLS
PRICE_CAP = P2_PRICE_CAP
ENDS = P2_ENDS
QUANTITY_RULE = f"floor({P2_ORDER_NOTIONAL_KRW} KRW / limit price), min 1 share"
_POLL_SECONDS = 10
_MAX_BOOK_AGE = timedelta(seconds=5)


def _now() -> datetime:
    return datetime.now(KST)


def _alert(
    kind: str, summary: str, *, event_key: str, fields: dict[str, Any] | None = None
) -> None:
    """Emit an hk 7441 pilot-safety alert; fail-open, never raises."""
    try:
        from app.services.pilot_safety import alerts

        alerts.alert(kind, summary, event_key=event_key, fields=fields)
    except Exception:  # noqa: BLE001 - alerting is fail-open by contract
        pass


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
    # Only the runner's own entries: another origin's open entry is not ours to
    # exit; it still blocks a new P2 buy through claim admission (hk 8457).
    claims = {
        event.signal_id: event
        for event in events
        if event.kind == "claim" and claim_origin(event.payload) == P2_RUNNER_ORIGIN
    }
    fills = {
        event.signal_id: event
        for event in events
        if event.kind == "filled" and event.signal_id in claims
    }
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
            or claim_origin(claim.payload) != P2_RUNNER_ORIGIN
        ):
            continue
        details = await adapter.recorded_fill_details(
            symbol=claim.payload["symbol"],
            side=claim.payload["side"],
            order_no=fill.payload["order_no"],
            claimed_at=claim.at,
            fill_price=fill.payload["fill_price"],
            quantity=payload_quantity(fill.payload),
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
    symbol: str | None = None,
    level_plan_id: int | None = None,
    confirm: bool = False,
    clock: Callable[[], datetime] = _now,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    broker_name: Broker = "kis",
    plan_loader: PlanLoader = load_newest_live_plan,
) -> dict[str, Any]:
    if (symbol is None) == (level_plan_id is None):
        raise ValueError("pass exactly one of symbol or level_plan_id")
    if symbol is not None and symbol not in SYMBOLS:
        raise ValueError("symbol is outside the registered P2 schedule")
    if broker_name not in ("kis", "toss"):
        raise ValueError("P2 broker must be kis or toss")
    run_start = clock().astimezone(KST)
    deadlines = session_deadlines(session, run_start)
    # hk 8213: a plan id only selects the entry symbol and tags the buy claim.
    # It is checked here, before any broker, Redis or journal write.
    plan_report: dict[str, Any] = {}
    plan_tag: dict[str, Any] = {}
    if symbol is None:
        pick = await select_level_plan(
            level_plan_id,
            market=P2_PLAN_MARKET,
            pilot_symbols=SYMBOLS,
            now=run_start,
            loader=plan_loader,
        )
        symbol = pick.symbol
        plan_report = pick.report()
        plan_tag = pick.claim_tag()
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
            "quantity": QUANTITY_RULE,
            "new_order_cutoff": deadlines.new_order_cutoff.isoformat(),
            "cancel_cutoff": deadlines.cancel_cutoff.isoformat(),
            "krx_after_market": "unsupported_by_documented_api",
        } | plan_report
    if not confirm:
        return {
            "mode": "dry_run",
            "symbol": symbol,
            "session": session,
            "venue": "NXT",
            "entry": "best_ask" if marketable else "best_bid",
            "quantity": QUANTITY_RULE,
            "new_order_cutoff": deadlines.new_order_cutoff.isoformat(),
            "cancel_cutoff": deadlines.cancel_cutoff.isoformat(),
            "krx_after_market": "unsupported_by_documented_api",
        } | plan_report
    if os.environ.get(GATE) != "true":
        raise PermissionError("P2 live gate must be exactly true")
    if broker_name == "toss" and os.environ.get(toss_broker.TOSS_GATE) != "true":
        raise PermissionError("P2 Toss gate must be exactly true")
    if (
        len(SYMBOLS),
        PRICE_CAP,
        P2_PRICE_CAP,
        ENDS,
    ) != (10, 1_500_000, 1_500_000, date(2026, 12, 31)):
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
            if claim_origin(events[0].payload) != P2_RUNNER_ORIGIN:
                # Recovery and cutoff cancel of another origin's leg are not ours.
                return {
                    "status": "pending_on_other_origin",
                    "signal_id": signal,
                    "origin": claim_origin(events[0].payload),
                }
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
        entry_quantity: int | None = None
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
            entry_quantity = payload_quantity(fill.payload)
        now = clock().astimezone(KST)
        global_blocked = side == "buy" and await journal.global_kill_blocked()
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
        # An exit sells exactly the entry's proven quantity; an entry follows
        # the locked notional rule (hk 8217).
        quantity = (
            entry_quantity if entry_quantity is not None else p2_order_quantity(price)
        )
        claimed = False
        # Only the entry the plan authorized carries its provenance; a sell of an
        # open position never does, even when a plan id was given.
        claim_tag = plan_tag if side == "buy" else {}
        route: dict[str, Any] = (
            {
                "broker": "toss",
                "client_order_id": toss_broker.client_order_id(
                    signal_id=signal,
                    symbol=symbol,
                    side=side,
                    price=price,
                    at=now,
                    quantity=quantity,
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
            claim_tag: dict[str, Any] = claim_tag,
            quantity: int = quantity,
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
                    "quantity": quantity,
                    "session": session,
                    "venue": "NXT",
                    "book": final_book,
                    "entry_signal_id": entry_id,
                    "entry_price": entry_price,
                }
                | claim_tag
                | route,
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
                    quantity=quantity,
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
                    quantity=quantity,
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
            if side == "sell":
                _alert(
                    "exit_refused", "P2 existing exit guard refused", event_key=signal
                )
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
