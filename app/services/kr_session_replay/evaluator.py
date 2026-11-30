"""Fix a level plan at a decision time and judge it only against quotes (hk 7589).

Pure: no clock, no database, no broker.

Inputs are frozen at ``decision_at``: a stored daily bar counts only when its
current value was written by then (``ingested_at <= decision_at``; a later
write means the value seen now may not be the value seen then), and today's
KRX regular-session bar is rebuilt only from minute rows first received by
then, applying the hk 6757 auction revision only when it was stored by then.
The plan is ``level-plan-v1`` (hk 7464 ``build_plan``, market ``kr_nxt``)
with its expiry set to the end of the NXT after-market of the replayed day.

Fills: a buy fills only against the next stored ask at or below its limit and
an exit only against the next stored bid, each limited to the displayed size
of that one snapshot. A bar that touched a price is reported as
``bar_touch_not_fill`` evidence and never as a fill. Without a stored quote
tape every fill is ``unknown`` with the tape's reason.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import ROUND_CEILING, Decimal
from typing import Any

from app.services.kr_session_replay.model import (
    KRX,
    NTX,
    BookLevel,
    DailyBar,
    MinuteBar,
    Quote,
    QuoteTape,
)
from app.services.kr_session_replay.segments import (
    AFTER_START,
    KST,
    at_kst,
    dec,
    first_touch,
    iso_kst,
    kst,
)
from app.services.level_plans.rules import Bar, Plan, PlanRequest, build_plan

#: Same rates as the KIS live NXT P2 pilot (``kis_live_p2_costs``): 0.015%
#: commission per side, 0.20% sell tax and fees.
COMMISSION_RATE = Decimal("0.00015")
SELL_TAX_RATE = Decimal("0.0020")

REGULAR_OPEN = time(9, 0)
AUCTION_START = time(15, 30)

#: Per-symbol outcome vocabulary.
OUTCOMES = (
    "unsupported_session",
    "no_signal",
    "unknown",
    "unfilled",
    "partial",
    "executable",
)


@dataclass(frozen=True, slots=True)
class Fill:
    at: datetime
    price: Decimal  # volume-weighted over the levels taken
    quantity: Decimal
    levels: tuple[BookLevel, ...]


@dataclass(frozen=True, slots=True)
class DecisionInputs:
    bars: tuple[Bar, ...]
    readiness: dict[str, Any]


def _bar_from_daily(row: DailyBar) -> Bar:
    return Bar(
        time=row.time,
        open=row.open,
        high=row.high,
        low=row.low,
        close=row.close,
        volume=row.volume,
    )


def today_regular_bar(
    minutes: Sequence[MinuteBar], day: date, decision_at: datetime
) -> tuple[Bar | None, dict[str, Any]]:
    """Today's KRX regular bar from minute rows first received by ``decision_at``."""
    regular: list[tuple[MinuteBar, tuple]] = []
    auction: tuple[MinuteBar, tuple] | None = None
    late_rows = 0
    for bar in minutes:
        local = kst(bar.start)
        if bar.venue != KRX or local.date() != day:
            continue
        if not (REGULAR_OPEN <= local.time() <= AUCTION_START):
            continue
        if bar.retrieved_at > decision_at:
            late_rows += 1
            continue
        values = bar.known_at(decision_at)
        if values[4] <= 0:
            continue
        if local.time() == AUCTION_START:
            auction = (bar, values)
        else:
            regular.append((bar, values))
    readiness: dict[str, Any] = {
        "regular_rows_known": len(regular),
        "rows_received_after_decision": late_rows,
    }
    if auction is None:
        readiness["today_bar"] = "auction_close_not_known_at_decision"
        return None, readiness
    rows = sorted([*regular, auction], key=lambda item: item[0].start)
    closing_bar, closing = auction
    readiness["today_bar"] = "rebuilt_from_minutes"
    readiness["close_basis"] = (
        "auction_revision" if closing[5] == "revision" else "unrevised_auction_bar"
    )
    readiness["auction_revised_after_decision"] = (
        closing_bar.revised_at is not None and closing_bar.revised_at > decision_at
    )
    bar = Bar(
        time=datetime.combine(day, time(0), tzinfo=UTC),
        open=rows[0][1][0],
        high=max(values[1] for _, values in rows),
        low=min(values[2] for _, values in rows),
        close=closing[3],
        volume=sum((values[4] for _, values in rows), Decimal(0)),
    )
    return bar, readiness


#: Daily bars kept after resolving each to its value at the decision
#: (level-plan-v1 looks at most 60 back).
DAILY_HISTORY_LIMIT = 80


def held_at(row: DailyBar, decision_at: datetime) -> DailyBar | None:
    """The row as it stood at ``decision_at``, or ``None`` when unprovable.

    A row last written by the decision is its current value (every write moves
    ``ingested_at``). A row written later is recovered from the first revision
    logged after the decision when that revision's ``prev_ingested_at`` is at
    or before the decision: its ``prev_*`` values were then the stored values.
    A settlement confirmation (same values) recovers the same values.
    """
    if row.ingested_at is None:
        return None
    if row.ingested_at <= decision_at:
        return row
    revision = row.next_revision
    if (
        revision is None
        or revision.observed_at <= decision_at
        or revision.prev_ingested_at > decision_at
    ):
        return None
    return DailyBar(
        time=row.time,
        open=revision.prev_open,
        high=revision.prev_high,
        low=revision.prev_low,
        close=revision.prev_close,
        volume=revision.prev_volume,
        ingested_at=revision.prev_ingested_at,
        first_received_at=row.first_received_at,
    )


def decision_inputs(
    daily: Sequence[DailyBar],
    minutes: Sequence[MinuteBar],
    day: date,
    decision_at: datetime,
) -> DecisionInputs:
    history: list[Bar] = []
    recovered = 0
    unproven = 0
    unknown_write = 0
    for row in daily:
        if row.time.astimezone(KST).date() >= day:
            continue
        if row.ingested_at is None:
            unknown_write += 1
            continue
        held = held_at(row, decision_at)
        if held is None:
            unproven += 1
            continue
        if held is not row:
            recovered += 1
        history.append(_bar_from_daily(held))
    history.sort(key=lambda bar: bar.time)
    history = history[-DAILY_HISTORY_LIMIT:]
    today, today_readiness = today_regular_bar(minutes, day, decision_at)
    bars = (*history, today) if today is not None else tuple(history)
    readiness = {
        "daily_bars_used": len(history),
        "daily_bars_recovered_from_revision": recovered,
        "daily_bars_value_at_decision_unproven": unproven,
        "daily_bars_write_time_unknown": unknown_write,
        "last_daily_bar": history[-1].time.astimezone(KST).date().isoformat()
        if history
        else None,
        **today_readiness,
    }
    return DecisionInputs(bars=tuple(bars), readiness=readiness)


def replay_plan(
    symbol: str,
    inputs: DecisionInputs,
    *,
    decision_at: datetime,
    expires_at: datetime,
    nxt_eligible: bool,
) -> Plan:
    return build_plan(
        PlanRequest(
            market="kr_nxt",
            symbol=symbol,
            bars=inputs.bars,
            cutoff=decision_at,
            observed_at=decision_at,
            expires_at=expires_at,
            nxt_eligible=nxt_eligible,
        )
    )


def _take(
    levels: Sequence[BookLevel], wanted: Decimal, acceptable
) -> tuple[Decimal, Decimal, tuple[BookLevel, ...]]:
    """Walk displayed levels that pass ``acceptable``; return (qty, notional, taken)."""
    remaining = wanted
    notional = Decimal(0)
    taken: list[BookLevel] = []
    for level in levels:
        if remaining <= 0 or not acceptable(level.price):
            break
        if level.quantity <= 0:
            continue
        size = min(remaining, level.quantity)
        taken.append(BookLevel(price=level.price, quantity=size))
        notional += size * level.price
        remaining -= size
    return wanted - remaining, notional, tuple(taken)


def _fill(at: datetime, quantity: Decimal, notional: Decimal, taken) -> Fill:
    return Fill(at=at, price=notional / quantity, quantity=quantity, levels=taken)


def _window(tape: QuoteTape, after: datetime, before: datetime) -> list[Quote]:
    return sorted(
        (
            quote
            for quote in tape.quotes
            if quote.venue == NTX and after < quote.received_at < before
        ),
        key=lambda quote: quote.received_at,
    )


def buy_fill(
    tape: QuoteTape,
    *,
    limit: Decimal,
    quantity: Decimal,
    after: datetime,
    before: datetime,
) -> Fill | None:
    """Next stored ask at or below ``limit``; one snapshot's displayed size."""
    for quote in _window(tape, after, before):
        if not quote.asks or quote.asks[0].price > limit:
            continue
        filled, notional, taken = _take(quote.asks, quantity, lambda p: p <= limit)
        if filled > 0:
            return _fill(quote.received_at, filled, notional, taken)
    return None


def exit_fill(
    tape: QuoteTape,
    *,
    target: Decimal,
    stop: Decimal,
    quantity: Decimal,
    after: datetime,
    before: datetime,
    session_complete: bool = True,
) -> tuple[str, Fill | None]:
    """Next stored bid that meets the target (limit) or breaks the stop.

    Without either, the position is sold at the session's last stored bids
    (``expiry``) — but only once the session is complete; before that the
    exit is ``open``. Returns ``(kind, fill)``; ``fill`` is ``None`` when no
    stored bid exists for the chosen exit.
    """
    quotes = _window(tape, after, before)
    for quote in quotes:
        if not quote.bids:
            continue
        best = quote.bids[0].price
        if best >= target:
            filled, notional, taken = _take(quote.bids, quantity, lambda p: p >= target)
            if filled > 0:
                return "target", _fill(quote.received_at, filled, notional, taken)
            continue
        if best <= stop:
            filled, notional, taken = _take(quote.bids, quantity, lambda p: True)
            if filled > 0:
                return "stop", _fill(quote.received_at, filled, notional, taken)
    if not session_complete:
        return "open", None
    last = next((quote for quote in reversed(quotes) if quote.bids), None)
    if last is None:
        return "expiry", None
    filled, notional, taken = _take(last.bids, quantity, lambda p: True)
    if filled <= 0:
        return "expiry", None
    return "expiry", _fill(last.received_at, filled, notional, taken)


def _fill_json(fill: Fill | None) -> dict[str, Any] | None:
    if fill is None:
        return None
    return {
        "at": iso_kst(fill.at),
        "price": dec(fill.price),
        "quantity": dec(fill.quantity),
        "levels": [
            {"price": dec(level.price), "quantity": dec(level.quantity)}
            for level in fill.levels
        ],
    }


def _touch_json(bar: MinuteBar | None, price: Decimal) -> dict[str, Any]:
    if bar is None:
        return {"kind": "bar_touch_not_fill", "price": dec(price), "bar_start": None}
    return {
        "kind": "bar_touch_not_fill",
        "price": dec(price),
        "bar_start": iso_kst(bar.start),
        "bar_high": dec(bar.high),
        "bar_low": dec(bar.low),
    }


def leg_cost(notional: Decimal, side: str) -> Decimal:
    rate = COMMISSION_RATE + (SELL_TAX_RATE if side == "sell" else Decimal(0))
    return (notional * rate).to_integral_value(rounding=ROUND_CEILING)


def evaluate(
    plan: Plan,
    tape: QuoteTape,
    after_bars: Sequence[MinuteBar],
    *,
    decision_at: datetime,
    session_end: datetime,
    observed_until: datetime | None = None,
) -> dict[str, Any]:
    """Signal, would-be order, entry, exit and P&L for one symbol.

    The plan's inputs stop at ``decision_at``; the order, its quotes and its
    bar-touch evidence live in the NXT after-market window only, from the
    later of the decision and 16:00 KST to ``session_end``. ``observed_until``
    is when the replay ran: before ``session_end`` the window is still open, so
    nothing is ``unfilled`` and no expiry exit is taken yet.
    """
    window_start = max(
        decision_at, at_kst(session_end.astimezone(KST).date(), AFTER_START)
    )
    session_complete = observed_until is None or observed_until >= session_end
    signal = {
        "state": plan.state,
        "reason_code": plan.reason_code,
        "rationale_codes": list(plan.rationale_codes),
        "atr": dec(plan.atr),
        "support": dec(plan.support_price),
        "resistance": dec(plan.resistance_price),
        "last_bar_at": plan.last_bar_at.astimezone(KST).date().isoformat()
        if plan.last_bar_at
        else None,
    }
    if plan.state != "active":
        outcome = (
            "unsupported_session"
            if plan.reason_code == "symbol_not_nxt_eligible"
            else "no_signal"
        )
        return {
            "signal": signal,
            "would_be_order": None,
            "entry": None,
            "exit": None,
            "pnl": None,
            "outcome": outcome,
            "outcome_reason": plan.reason_code,
        }

    limit = plan.buy_limit_price
    quantity = plan.quantity
    target = plan.sell_target_price
    stop = plan.stop_price
    if limit is None or quantity is None or target is None or stop is None:
        raise ValueError("active_plan_missing_levels")
    order = {
        "side": "buy",
        "venue": "NXT",
        "session": "nxt_after",
        "order_type": "limit",
        "limit_price": dec(limit),
        "max_price": dec(plan.buy_max_price),
        "quantity": dec(quantity),
        "notional": dec(plan.notional),
        "target_price": dec(target),
        "stop_price": dec(stop),
        "invalidation_price": dec(plan.invalidation_price),
        "valid_from": iso_kst(window_start),
        "valid_until": iso_kst(plan.valid_until),
        "mock_only": plan.mock_only,
    }
    ntx_after = [bar for bar in after_bars if bar.venue == NTX]
    entry_touch = first_touch(
        ntx_after, limit, side="at_or_below", after=window_start, before=session_end
    )
    touch_from = entry_touch.start if entry_touch is not None else session_end
    exit_touches = {
        "target": _touch_json(
            first_touch(
                ntx_after,
                target,
                side="at_or_above",
                after=touch_from,
                before=session_end,
            ),
            target,
        ),
        "stop": _touch_json(
            first_touch(
                ntx_after,
                stop,
                side="at_or_below",
                after=touch_from,
                before=session_end,
            ),
            stop,
        ),
    }

    def no_entry(status: str, reason: str, exit_reason: str) -> dict[str, Any]:
        return {
            "signal": signal,
            "would_be_order": order,
            "entry": {
                "status": status,
                "reason": reason,
                "fill": None,
                "evidence": _touch_json(entry_touch, limit),
            },
            "exit": {
                "status": "not_reached",
                "reason": exit_reason,
                "kind": None,
                "fill": None,
                "evidence": exit_touches,
            },
            "pnl": {"net": None, "reason": exit_reason},
            "outcome": status,
            "outcome_reason": reason,
        }

    if tape.status != "available":
        return no_entry("unknown", tape.reason or "no_stored_quote", "entry_unknown")
    if not _window(tape, window_start, session_end):
        return no_entry("unknown", "no_nxt_quote_in_window", "entry_unknown")
    entry = buy_fill(
        tape, limit=limit, quantity=quantity, after=window_start, before=session_end
    )
    if entry is None:
        if not session_complete:
            return no_entry("unknown", "session_not_closed", "entry_unknown")
        return no_entry("unfilled", "no_stored_ask_at_or_below_limit", "not_entered")
    entry_status = "filled" if entry.quantity == quantity else "partial"
    kind, sold = exit_fill(
        tape,
        target=target,
        stop=stop,
        quantity=entry.quantity,
        after=entry.at,
        before=session_end,
        session_complete=session_complete,
    )
    if kind == "open":
        exit_status, exit_reason = "unknown", "session_not_closed"
    elif sold is None:
        exit_status, exit_reason = "unknown", "no_stored_bid_for_exit"
    elif sold.quantity < entry.quantity:
        exit_status, exit_reason = "partial", "displayed_bid_size_short"
    else:
        exit_status, exit_reason = "filled", None
    pnl: dict[str, Any]
    if sold is None or sold.quantity != entry.quantity:
        pnl = {"net": None, "reason": "exit_not_fully_proven"}
    else:
        bought = entry.price * entry.quantity
        received = sold.price * sold.quantity
        buy_cost = leg_cost(bought, "buy")
        sell_cost = leg_cost(received, "sell")
        gross = received - bought
        pnl = {
            "gross": dec(gross),
            "buy_cost": dec(buy_cost),
            "sell_cost": dec(sell_cost),
            "net": dec(gross - buy_cost - sell_cost),
            "reason": None,
        }
    if entry_status == "filled" and exit_status == "filled":
        outcome, outcome_reason = "executable", None
    elif exit_status == "unknown":
        outcome, outcome_reason = "unknown", exit_reason
    else:
        outcome = "partial"
        outcome_reason = (
            "displayed_ask_size_short" if entry_status == "partial" else exit_reason
        )
    return {
        "signal": signal,
        "would_be_order": order,
        "entry": {
            "status": entry_status,
            "reason": None if entry_status == "filled" else "displayed_ask_size_short",
            "fill": _fill_json(entry),
            "evidence": _touch_json(entry_touch, limit),
        },
        "exit": {
            "status": exit_status,
            "reason": exit_reason,
            "kind": kind,
            "fill": _fill_json(sold),
            "evidence": exit_touches,
        },
        "pnl": pnl,
        "outcome": outcome,
        "outcome_reason": outcome_reason,
    }


__all__ = [
    "COMMISSION_RATE",
    "OUTCOMES",
    "SELL_TAX_RATE",
    "DecisionInputs",
    "Fill",
    "buy_fill",
    "decision_inputs",
    "evaluate",
    "exit_fill",
    "leg_cost",
    "replay_plan",
    "today_regular_bar",
]
