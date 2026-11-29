"""Candidates, the three arms, metrics and the pre-registered verdict (pure).

``run_study`` is the only entry point; it takes already-read inputs (``StudyInputs``)
and never touches a database, the network or the clock.
"""

from __future__ import annotations

import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from research.kr_disclosure_hold.events import Receipt, hold_state, window_receipts
from research.kr_disclosure_hold.market import (
    DayFeature,
    Fill,
    MinuteBar,
    compute_day_features,
    decision_instant,
    fill_candidate,
    select_candidates,
)
from research.kr_disclosure_hold.spec import (
    ARM_A,
    ARM_B,
    ARM_C,
    FILL_OK,
    HOLD_SESSIONS,
    LEGS,
    MAX_UNKNOWN_SHARE,
    MIN_FILLED_TRADES,
    MIN_SKIPPED_TRADES,
    STATE_HELD,
    UNKNOWN_STATES,
)


@dataclass(frozen=True)
class StudyInputs:
    window_sessions: tuple[date, ...]  # sessions of the window, ascending
    sessions_all: tuple[date, ...]  # lookback + window + one session after, ascending
    bars: Mapping[date, Mapping[str, Sequence[MinuteBar]]]  # per session, per symbol
    receipts: Mapping[str, Sequence[Receipt]]  # per symbol
    collected_days: frozenset[date]  # sessions whose DART partition is succeeded


@dataclass(frozen=True)
class Candidate:
    day: date
    symbol: str
    leg: str
    tv15: Decimal
    hold_state: str
    held_kinds: tuple[str, ...]
    fill: Fill

    @property
    def filled(self) -> bool:
        return self.fill.state == FILL_OK


def hold_window(
    sessions_all: Sequence[date], day: date, sessions: int = HOLD_SESSIONS
) -> tuple[date, ...]:
    """The ``sessions`` trading sessions before ``day``, plus ``day`` itself."""
    index = sessions_all.index(day)
    start = max(0, index - sessions)
    return tuple(sessions_all[start : index + 1])


def build_candidates(
    inputs: StudyInputs,
) -> tuple[list[Candidate], dict[date, dict[str, DayFeature]]]:
    """Every leg candidate of every window session, with its hold state and fill."""
    candidates: list[Candidate] = []
    features_by_day: dict[date, dict[str, DayFeature]] = {}
    sessions_all = list(inputs.sessions_all)
    for day in inputs.window_sessions:
        day_bars = dict(inputs.bars.get(day, {}))
        features = compute_day_features(day, day_bars)
        features_by_day[day] = features
        legs = select_candidates(features)
        index = sessions_all.index(day)
        next_day = sessions_all[index + 1] if index + 1 < len(sessions_all) else None
        next_bars = inputs.bars.get(next_day, {}) if next_day else {}
        window_days = hold_window(sessions_all, day)
        collection_complete = all(d in inputs.collected_days for d in window_days)
        for leg in LEGS:
            for symbol in legs[leg]:
                receipts = window_receipts(inputs.receipts.get(symbol, ()), window_days)
                state, kinds = hold_state(
                    receipts, decision_instant(day), day, collection_complete
                )
                feature = features[symbol]
                fill = fill_candidate(
                    feature,
                    day_bars.get(symbol, ()),
                    next_bars.get(symbol, ()),
                )
                candidates.append(
                    Candidate(
                        day, symbol, leg, feature.tv15 or Decimal(0), state, kinds, fill
                    )
                )
    return candidates, features_by_day


def arms_for_leg(candidates: Sequence[Candidate]) -> dict[str, list[Candidate]]:
    """A, B and C arms of one leg, on filled candidates only."""
    filled = [c for c in candidates if c.filled]
    arm_a = sorted(filled, key=lambda c: (c.day, c.symbol))
    arm_b = [c for c in arm_a if c.hold_state != STATE_HELD]
    by_day: dict[date, list[Candidate]] = {}
    for c in arm_a:
        by_day.setdefault(c.day, []).append(c)
    removed_c: set[tuple[date, str]] = set()
    for group in by_day.values():
        held_count = sum(1 for c in group if c.hold_state == STATE_HELD)
        ranked = sorted(group, key=lambda c: (c.tv15, c.symbol))
        for c in ranked[:held_count]:
            removed_c.add((c.day, c.symbol))
    arm_c = [c for c in arm_a if (c.day, c.symbol) not in removed_c]
    return {ARM_A: arm_a, ARM_B: arm_b, ARM_C: arm_c}


def _median(values: Sequence[Decimal]) -> Decimal | None:
    return statistics.median(values) if values else None


def _mean(values: Sequence[Decimal]) -> Decimal | None:
    return sum(values, Decimal(0)) / Decimal(len(values)) if values else None


def _quartile_means(values: Sequence[Decimal]) -> tuple[Decimal | None, Decimal | None]:
    ordered = sorted(values)
    k = len(ordered) // 4
    if k < 1:
        return None, None
    return _mean(ordered[-k:]), _mean(ordered[:k])


def _max_drawdown(daily: Sequence[Decimal]) -> Decimal:
    equity = Decimal(1)
    peak = Decimal(1)
    worst = Decimal(0)
    for r in daily:
        equity *= Decimal(1) + r
        peak = max(peak, equity)
        drawdown = equity / peak - Decimal(1)
        worst = min(worst, drawdown)
    return worst


def _daily_series(
    trades: Sequence[Candidate], sessions: Sequence[date]
) -> list[Decimal]:
    entered: dict[date, list[Decimal]] = {}
    for c in trades:
        entered.setdefault(c.day, []).append(c.fill.net)  # type: ignore[arg-type]
    series: list[Decimal] = []
    for day in sessions:
        nets = entered.get(day)
        series.append(_mean(nets) if nets else Decimal(0))  # type: ignore[arg-type]
    return series


def arm_metrics(
    trades: Sequence[Candidate],
    leg_candidates: Sequence[Candidate],
    sessions: Sequence[date],
) -> dict:
    nets = [c.fill.net for c in trades]  # type: ignore[misc]
    top, bottom = _quartile_means(nets)  # type: ignore[arg-type]
    slippage = [c.fill.slippage for c in trades if c.fill.slippage is not None]
    return {
        "n": len(trades),
        "entry_rate": (
            str(Decimal(len(trades)) / Decimal(len(leg_candidates)))
            if leg_candidates
            else None
        ),
        "median_net": _str(_median(nets)),  # type: ignore[arg-type]
        "mean_net": _str(_mean(nets)),  # type: ignore[arg-type]
        "share_positive": (
            str(Decimal(sum(1 for x in nets if x > 0)) / Decimal(len(nets)))
            if nets
            else None
        ),
        "top25_mean_net": _str(top),
        "bottom25_mean_net": _str(bottom),
        "max_drawdown": _str(_max_drawdown(_daily_series(trades, sessions))),
        "mean_entry_slippage": _str(_mean(slippage)),
    }


def _str(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def _counts(items: Sequence[Candidate], key) -> dict[str, int]:
    out: dict[str, int] = {}
    for item in items:
        for k in key(item):
            out[k] = out.get(k, 0) + 1
    return dict(sorted(out.items()))


def leg_report(
    leg: str, candidates: Sequence[Candidate], sessions: Sequence[date]
) -> dict:
    """Arms, skipped-set accounting, state counts and the verdict for one leg."""
    arms = arms_for_leg(candidates)
    a, b, c = arms[ARM_A], arms[ARM_B], arms[ARM_C]
    skipped = [x for x in a if x.hold_state == STATE_HELD]
    skipped_nets = [x.fill.net for x in skipped]  # type: ignore[misc]
    losses_avoided = -sum((n for n in skipped_nets if n < 0), Decimal(0))
    gains_missed = sum((n for n in skipped_nets if n > 0), Decimal(0))
    unknown_share = (
        Decimal(sum(1 for x in a if x.hold_state in UNKNOWN_STATES)) / Decimal(len(a))
        if a
        else Decimal(1)
    )
    arm_stats = {
        name: arm_metrics(trades, candidates, sessions) for name, trades in arms.items()
    }
    verdict = _verdict(a, b, c, skipped, unknown_share)
    return {
        "leg": leg,
        "candidates": len(candidates),
        "filled": sum(1 for x in candidates if x.filled),
        "fill_states": _counts(candidates, lambda x: (x.fill.state,)),
        "hold_states_filled": _counts(a, lambda x: (x.hold_state,)),
        "skipped_by_kind": _counts(skipped, lambda x: x.held_kinds),
        "unknown_share": str(unknown_share),
        "skipped": {
            "n": len(skipped),
            "sum_net": _str(sum(skipped_nets, Decimal(0))),
            "losses_avoided": _str(losses_avoided),
            "gains_missed": _str(gains_missed),
        },
        "arms": arm_stats,
        "verdict": verdict,
    }


def _verdict(a, b, c, skipped, unknown_share: Decimal) -> str:
    if (
        len(a) < MIN_FILLED_TRADES
        or len(skipped) < MIN_SKIPPED_TRADES
        or unknown_share > MAX_UNKNOWN_SHARE
    ):
        return "INSUFFICIENT"
    if not b or not c:
        return "FAIL"
    median_b = _median([x.fill.net for x in b])  # type: ignore[misc]
    median_a = _median([x.fill.net for x in a])  # type: ignore[misc]
    median_c = _median([x.fill.net for x in c])  # type: ignore[misc]
    mean_b = _mean([x.fill.net for x in b])  # type: ignore[misc]
    mean_c = _mean([x.fill.net for x in c])  # type: ignore[misc]
    skipped_sum = sum((x.fill.net for x in skipped), Decimal(0))  # type: ignore[misc]
    if (
        median_b > median_a  # type: ignore[operator]
        and median_b > median_c  # type: ignore[operator]
        and mean_b > mean_c  # type: ignore[operator]
        and skipped_sum < 0
    ):
        return "PASS"
    return "FAIL"


def run_study(inputs: StudyInputs) -> dict:
    """Whole study over the window: a report per leg, with the candidate-level rows."""
    candidates, _features = build_candidates(inputs)
    report: dict = {
        "legs": {},
        "sessions": len(inputs.window_sessions),
        "sessions_without_bars": [
            d.isoformat() for d in inputs.window_sessions if not inputs.bars.get(d)
        ],
    }
    for leg in LEGS:
        leg_candidates = [c for c in candidates if c.leg == leg]
        report["legs"][leg] = leg_report(leg, leg_candidates, inputs.window_sessions)
    report["candidate_rows"] = [
        {
            "day": c.day.isoformat(),
            "symbol": c.symbol,
            "leg": c.leg,
            "tv15": str(c.tv15),
            "hold_state": c.hold_state,
            "held_kinds": list(c.held_kinds),
            "fill_state": c.fill.state,
            "net": _str(c.fill.net),
        }
        for c in candidates
    ]
    return report


__all__ = [
    "StudyInputs",
    "Candidate",
    "build_candidates",
    "arms_for_leg",
    "leg_report",
    "run_study",
]
