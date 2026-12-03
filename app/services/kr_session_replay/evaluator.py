"""Fix a level plan at a decision time and judge it only against quotes (hk 7589).

Pure: no clock, no database, no broker.

Inputs are frozen at ``decision_at``: a stored daily bar counts only when its
current value was written by then (``ingested_at <= decision_at``; a later
write means the value seen now may not be the value seen then), and today's
KRX regular-session bar is rebuilt only from minute rows first received by
then, applying the hk 6757 auction revision only when it was stored by then.
The plan is ``level-plan-v1`` (hk 7464 ``build_plan``, market ``kr_nxt``)
with its expiry set to the end of the NXT after-market of the replayed day.

Fills come only from recorded NXT books (hk 7639, ``fill_check``): the buy
limit is ``fillable`` on a book whose asks at or below the limit cover the
quantity, ``not_fillable`` when books cover the whole window and none did,
and ``undeterminable`` otherwise (no tape, no book in the window, a reconnect
gap, the tape ending early, or the session still open). A bar that touched a
price is reported as ``bar_touch_not_fill`` evidence and never as a fill.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_CEILING, Decimal
from typing import Any

from app.services.kr_decision_close import decision_close
from app.services.kr_session_replay.fill_check import (
    FILLABLE,
    NOT_FILLABLE,
    UNDETERMINABLE,
    Fill,
    FillCheck,
    limit_check,
    make_fill,
    take,
    timeline,
)
from app.services.kr_session_replay.model import (
    NTX,
    DailyBar,
    MinuteBar,
    OfficialClose,
    QuoteTape,
)
from app.services.kr_session_replay.segments import (
    AFTER_START,
    CLOSING_WINDOW_START,
    KST,
    at_kst,
    dec,
    first_touch,
    iso_kst,
)
from app.services.level_plans.rules import Bar, Plan, PlanRequest, build_plan

#: Same rates as the KIS live NXT P2 pilot (``kis_live_p2_costs``): 0.015%
#: commission per side, 0.20% sell tax and fees.
COMMISSION_RATE = Decimal("0.00015")
SELL_TAX_RATE = Decimal("0.0020")

#: Per-symbol outcome vocabulary.
OUTCOMES = (
    "unsupported_session",
    "no_signal",
    UNDETERMINABLE,
    NOT_FILLABLE,
    "partial",
    "executable",
)

#: NXT runs a continuous after-market from 15:40 KST; a book recorded from
#: then on can be the book standing when the order goes live.
NXT_AFTER_BOOK_FROM = CLOSING_WINDOW_START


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
    official: OfficialClose | None = None,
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
    today, today_readiness = decision_close(minutes, day, decision_at, official)
    bars = (*history, today.bar) if today is not None else tuple(history)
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


@dataclass(frozen=True, slots=True)
class ExitResult:
    status: str  # filled | partial | undeterminable
    reason: str | None
    kind: str | None  # target | stop | expiry
    fill: Fill | None = None
    book_received_at: datetime | None = None


def _sell_into_bids(quote, quantity: Decimal, at: datetime) -> Fill | None:
    levels = sorted(
        (level for level in quote.bids if level.quantity > 0),
        key=lambda level: level.price,
        reverse=True,
    )
    filled, notional, taken = take(levels, quantity, lambda price: True)
    return make_fill(at, filled, notional, taken) if filled > 0 else None


def _exit_result(
    kind: str, fill: Fill | None, quantity: Decimal, received_at
) -> ExitResult:
    if fill is None:
        return ExitResult(UNDETERMINABLE, "no_bid_for_exit", kind)
    if fill.quantity < quantity:
        return ExitResult(
            "partial", "displayed_bid_size_short", kind, fill, received_at
        )
    return ExitResult("filled", None, kind, fill, received_at)


def exit_check(
    tape: QuoteTape,
    entry: FillCheck,
    *,
    target: Decimal,
    stop: Decimal,
    before: datetime,
    standing_from: datetime,
    session_complete: bool,
) -> ExitResult:
    """Exit of a filled entry from recorded NXT books.

    Target is a sell limit (the full quantity at or above the target in one
    book); the stop triggers once the best bid is at or below it and sells
    into the displayed bids. With neither by the close the position is sold
    into the last book's bids (``expiry``). Any unknown interval before the
    exit makes it ``undeterminable``: a trigger could have happened unseen.
    """
    if entry.fill is None:
        raise ValueError("exit_check_requires_a_fill")
    if entry.unobserved_before_fill:
        return ExitResult(UNDETERMINABLE, "entry_time_unproven", None)
    quantity = entry.fill.quantity
    after = entry.fill.at
    line = timeline(tape, after=after, before=before, standing_from=standing_from)
    last = None
    for event in line.events:
        gap = line.first_unknown(after, event.at)
        if gap is not None:
            return ExitResult(UNDETERMINABLE, gap.reason, None)
        bids = sorted(
            (level for level in event.quote.bids if level.quantity > 0),
            key=lambda level: level.price,
            reverse=True,
        )
        last = event
        if not bids:
            continue
        within = sum(
            (level.quantity for level in bids if level.price >= target), Decimal(0)
        )
        if within >= quantity:
            filled, notional, taken = take(bids, quantity, lambda p: p >= target)
            return ExitResult(
                "filled",
                None,
                "target",
                make_fill(event.at, filled, notional, taken),
                event.quote.received_at,
            )
        if bids[0].price <= stop:
            fill = _sell_into_bids(event.quote, quantity, event.at)
            return _exit_result("stop", fill, quantity, event.quote.received_at)
    if not session_complete:
        return ExitResult(UNDETERMINABLE, "session_not_closed", None)
    gap = line.first_unknown(after, before)
    if gap is not None:
        return ExitResult(UNDETERMINABLE, gap.reason, None)
    if last is None:
        return ExitResult(UNDETERMINABLE, "no_bid_for_exit", "expiry")
    fill = _sell_into_bids(last.quote, quantity, last.at)
    return _exit_result("expiry", fill, quantity, last.quote.received_at)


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
    nothing is ``not_fillable`` and no expiry exit is taken yet.
    """
    session_day = session_end.astimezone(KST).date()
    window_start = max(decision_at, at_kst(session_day, AFTER_START))
    standing_from = at_kst(session_day, NXT_AFTER_BOOK_FROM)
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

    entry = limit_check(
        tape,
        side="buy",
        limit=limit,
        quantity=quantity,
        after=window_start,
        before=session_end,
        standing_from=standing_from,
        session_complete=session_complete,
    )
    entry_json = {
        "status": entry.status,
        "reason": entry.reason,
        "fill": _fill_json(entry.fill),
        **{
            key: value
            for key, value in entry.to_json("buy").items()
            if key not in ("check", "reason")
        },
        "evidence": _touch_json(entry_touch, limit),
    }
    if entry.status != FILLABLE:
        exit_reason = (
            "not_entered" if entry.status == NOT_FILLABLE else "entry_undeterminable"
        )
        return {
            "signal": signal,
            "would_be_order": order,
            "entry": entry_json,
            "exit": {
                "status": "not_reached",
                "reason": exit_reason,
                "kind": None,
                "fill": None,
                "book_received_at": None,
                "evidence": exit_touches,
            },
            "pnl": {"net": None, "reason": exit_reason},
            "outcome": entry.status,
            "outcome_reason": entry.reason,
        }
    sold = exit_check(
        tape,
        entry,
        target=target,
        stop=stop,
        before=session_end,
        standing_from=standing_from,
        session_complete=session_complete,
    )
    bought_fill = entry.fill
    assert bought_fill is not None
    pnl: dict[str, Any]
    if sold.status != "filled" or sold.fill is None:
        pnl = {"net": None, "reason": "exit_not_fully_proven"}
    else:
        bought = bought_fill.price * bought_fill.quantity
        received = sold.fill.price * sold.fill.quantity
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
    if sold.status == "filled":
        outcome, outcome_reason = "executable", None
    elif sold.status == UNDETERMINABLE:
        outcome, outcome_reason = UNDETERMINABLE, sold.reason
    else:
        outcome, outcome_reason = "partial", sold.reason
    return {
        "signal": signal,
        "would_be_order": order,
        "entry": entry_json,
        "exit": {
            "status": sold.status,
            "reason": sold.reason,
            "kind": sold.kind,
            "fill": _fill_json(sold.fill),
            "book_received_at": iso_kst(sold.book_received_at),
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
    "ExitResult",
    "decision_inputs",
    "evaluate",
    "exit_check",
    "leg_cost",
    "replay_plan",
]
