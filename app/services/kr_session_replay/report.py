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

SCHEMA = "kr-session-replay/v1"

RULES = {
    "plan": "level-plan-v1 (hk 7464 build_plan), market kr_nxt, expiry = 20:00 KST of the replayed day",
    "inputs": (
        "daily KRX bars whose current value was written by the decision time "
        "(ingested_at <= decision); today's KRX regular bar rebuilt from minute rows "
        "first received by the decision time after 15:31 KST, superseded by the official daily bar after receipt"
    ),
    "buy_fill": "next stored NXT ask at or below the limit, one snapshot's displayed size",
    "exit_fill": (
        "next stored NXT bid at or above the target, or any bid once the best bid "
        "is at or below the stop; else the last stored bids before 20:00 (expiry)"
    ),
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
            status="none", reason="no_stored_nxt_book"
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
            stop_reason = ("unknown", "nxt_eligibility_unknown")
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
                "evidence": tape.evidence,
            },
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
