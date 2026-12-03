"""Assemble the KR session replay report (hk 7589). Pure."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Any

from app.services.kr_session_replay.evaluator import (
    COMMISSION_RATE,
    OUTCOMES,
    SELL_TAX_RATE,
    decision_inputs,
    evaluate,
    replay_plan,
)
from app.services.kr_session_replay.fill_check import (
    UNDETERMINABLE,
    book_at,
    book_json,
)
from app.services.kr_session_replay.model import (
    NTX,
    DailyBar,
    MinuteBar,
    OfficialClose,
    QuoteTape,
)
from app.services.kr_session_replay.segments import (
    AFTER_END,
    AFTER_START,
    at_kst,
    bars_between,
    dec,
    iso_kst,
    reconstruct,
    summarize,
)

SCHEMA = "kr-session-replay/v2"

RULES = {
    "plan": "level-plan-v1 (hk 7464 build_plan), market kr_nxt, expiry = 20:00 KST of the replayed day",
    "inputs": (
        "daily KRX bars whose current value was written by the decision time "
        "(ingested_at <= decision); today's KRX regular bar rebuilt from minute rows "
        "first received by the decision time after 15:31 KST, superseded by the official daily bar after receipt"
    ),
    "books": (
        "recorded NXT books (fillwire kis_book_tape, KIS H0NXASP0); a book is in "
        "effect from its receipt to the next book; the book standing when the order "
        "goes live is the last one received from 15:40 KST up to then; no book is "
        "known across a reconnect marker, before the first book without a standing "
        "one, or after the tape's last row"
    ),
    "buy_fill": (
        "fillable: a book with best ask <= limit and ask sizes at prices <= limit "
        "covering the quantity; not_fillable: books cover the whole window and none "
        "did (closest book recorded); undeterminable: no book in the window, any "
        "unknown interval in it, or the session still open"
    ),
    "exit_fill": (
        "target: a book whose bids >= target cover the quantity; stop: best bid <= "
        "stop sells into the displayed bids; else the bids of the book standing at "
        "20:00 (expiry); any unknown interval before the exit is undeterminable"
    ),
    "decision_inputs": "books received after the decision time are used only for the fill check",
    "bar_touch": "a bar reaching a price is evidence only (bar_touch_not_fill), never a fill",
    "costs": {
        "commission_rate_per_side": dec(COMMISSION_RATE),
        "sell_tax_and_fees_rate": dec(SELL_TAX_RATE),
        "rounding": "per leg, ceiling to 1 KRW",
        "source": "kis_live_p2_costs rates",
    },
    "outcomes": list(OUTCOMES),
}

NOT_EVALUATED = {
    "sell_candidates": "holdings at the decision time are not read; only the replay's own entry is exited",
    "account": "funds and order permission are not read; zero_funds and permission_refused are never inferred",
    "nxt_eligible": "kr_symbol_universe.nxt_eligible is the current value, not the value at the decision time",
    "halt_flags": "not read",
}


def build_report(
    *,
    day: date,
    decision_at: datetime,
    generated_at: datetime,
    trading_day: bool,
    symbols: Sequence[str],
    minutes: Mapping[str, Sequence[MinuteBar]],
    daily: Mapping[str, Sequence[DailyBar]],
    official: Mapping[str, OfficialClose],
    eligibility: Mapping[str, bool | None],
    tapes: Mapping[str, QuoteTape],
) -> dict[str, Any]:
    session_end = at_kst(day, AFTER_END)
    report: dict[str, Any] = {
        "schema": SCHEMA,
        "day": day.isoformat(),
        "decision_at": iso_kst(decision_at),
        "generated_at": iso_kst(generated_at),
        "session_closed": generated_at >= session_end,
        "trading_day": trading_day,
        "rules": RULES,
        "not_evaluated": NOT_EVALUATED,
        "symbols": [],
    }
    for symbol in symbols:
        bars = list(minutes.get(symbol, ()))
        tape = tapes.get(symbol) or QuoteTape(
            status="none", reason="book_tape_not_read"
        )
        session = reconstruct(bars, day, official.get(symbol))
        after = bars_between(bars, day, NTX, AFTER_START, AFTER_END)
        from_decision = [bar for bar in after if bar.start >= decision_at]
        remaining = int(
            (session_end - max(decision_at, at_kst(day, AFTER_START))).total_seconds()
            // 60
        )
        session["nxt_after_from_decision"] = summarize(
            from_decision, minutes_in_window=max(remaining, 0)
        )
        entry: dict[str, Any] = {"symbol": symbol, "session": session}
        eligible = eligibility.get(symbol)
        stop_reason = None
        if not trading_day:
            stop_reason = ("unsupported_session", "not_a_trading_day")
        elif eligible is None:
            stop_reason = (UNDETERMINABLE, "nxt_eligibility_unknown")
        if stop_reason is not None:
            entry["data_readiness"] = {
                "trading_day": trading_day,
                "nxt_eligible": eligible,
            }
            entry["plan"] = {
                "outcome": stop_reason[0],
                "outcome_reason": stop_reason[1],
            }
            report["symbols"].append(entry)
            continue
        inputs = decision_inputs(
            daily.get(symbol, ()), bars, day, decision_at, official.get(symbol)
        )
        plan = replay_plan(
            symbol,
            inputs,
            decision_at=decision_at,
            expires_at=session_end,
            nxt_eligible=eligible,
        )
        entry["data_readiness"] = {
            **inputs.readiness,
            "nxt_eligible": eligible,
            "nxt_quote_tape": {
                "status": tape.status,
                "reason": tape.reason,
                "quotes": len(tape.quotes),
                "resyncs": len(tape.resyncs),
                "covered_until": iso_kst(tape.covered_until),
                "evidence": tape.evidence,
            },
            # The last NXT book received at or before the decision: what was
            # visible when deciding. Later books only enter the fill check.
            "nxt_book_at_decision": book_json(book_at(tape, decision_at, day)),
            "session_closed": report["session_closed"],
        }
        entry["plan"] = evaluate(
            plan,
            tape,
            bars,
            decision_at=decision_at,
            session_end=session_end,
            observed_until=generated_at,
        )
        report["symbols"].append(entry)
    return report


__all__ = ["NOT_EVALUATED", "RULES", "SCHEMA", "build_report"]
