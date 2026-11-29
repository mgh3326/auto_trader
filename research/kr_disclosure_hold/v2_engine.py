"""KR disclosure-HOLD v2 on daily bars: candidates, hold states, fills, arms, verdict (pure).

No database, network or clock here. ``run_study`` takes inputs already read by
``v2_data.py`` (``V2Inputs``). The v1 intraday engine (``arms.py``) is not imported.
"""

from __future__ import annotations

import statistics
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from research.kr_disclosure_hold import v2_spec as spec
from research.kr_disclosure_hold.events import Receipt

# ---------------------------------------------------------------------------
# inputs
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DailyBar:
    """One KRX daily bar of a session (``public.kr_candles_1d``, venue KRX)."""

    symbol: str
    session: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    value: Decimal


@dataclass(frozen=True)
class V2Inputs:
    window_sessions: tuple[date, ...]  # sessions of the window, ascending
    sessions_all: tuple[date, ...]  # lookback + window + sessions after the window
    bars: Mapping[date, Mapping[str, DailyBar]]  # per session, per symbol
    receipts: Mapping[str, Sequence[Receipt]]  # per symbol, dilution disclosures
    collected_days: frozenset[date]  # sessions whose DART partition is succeeded


def complete(bar: DailyBar | None) -> bool:
    """A bar that can carry a fill or rank a symbol: traded, with positive prices."""
    return (
        bar is not None
        and bar.volume > 0
        and bar.value > 0
        and bar.open > 0
        and bar.close > 0
    )


def open_instant(day: date) -> datetime:
    """The KRX regular open of ``day`` (09:00 KST), timezone-aware."""
    return datetime.combine(day, spec.DECISION_TIME, tzinfo=spec.KST)


def hold_window_days(
    sessions_all: Sequence[date], day: date
) -> tuple[date, ...] | None:
    """The ``HOLD_SESSIONS`` trading sessions immediately before ``day`` (not ``day``)."""
    index = sessions_all.index(day)
    start = index - spec.HOLD_SESSIONS
    if start < 0:
        return None
    return tuple(sessions_all[start:index])


# ---------------------------------------------------------------------------
# hold states
# ---------------------------------------------------------------------------


def receipt_state(receipt: Receipt, open_at: datetime) -> str:
    """State of one dilution disclosure in the hold window, before precedence.

    Available instant = max(receipt time when known, first ingest). Without a first
    ingest time availability cannot be proven, so the state is ``unknown_time``
    (absence of proof is not evidence of no disclosure). Held only when the
    disclosure was available before the open.
    """
    if receipt.first_received_at is None:
        return spec.STATE_UNKNOWN_TIME
    available = receipt.first_received_at
    if receipt.receipt_at is not None:
        available = max(receipt.receipt_at, receipt.first_received_at)
    return spec.STATE_HELD if available < open_at else spec.STATE_LATE_INGEST


def hold_state(
    receipts: Iterable[Receipt], open_at: datetime
) -> tuple[str, tuple[str, ...]]:
    """Hold state of one candidate and the dilution kinds that made it ``held``.

    ``receipts`` are already restricted to the hold window. Precedence:
    ``held > unknown_time > late_ingest > no_disclosure``.
    """
    states: set[str] = set()
    held_kinds: set[str] = set()
    for receipt in receipts:
        state = receipt_state(receipt, open_at)
        states.add(state)
        if state == spec.STATE_HELD:
            held_kinds.add(receipt.kind)
    if spec.STATE_HELD in states:
        return spec.STATE_HELD, tuple(sorted(held_kinds))
    if spec.STATE_UNKNOWN_TIME in states:
        return spec.STATE_UNKNOWN_TIME, ()
    if spec.STATE_LATE_INGEST in states:
        return spec.STATE_LATE_INGEST, ()
    return spec.STATE_NONE, ()


# ---------------------------------------------------------------------------
# candidates from the bar of D-1 (the only data the decision uses)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Feature:
    symbol: str
    prev_close: Decimal
    prev_value: Decimal  # ranking key: D-1 traded value (KRW)


@dataclass
class DayDiagnostics:
    days: int = 0
    days_without_universe: int = 0
    incomplete_history: int = 0
    not_covered_days: int = 0


def _median(values: Sequence[Decimal]) -> Decimal | None:
    return statistics.median(values) if values else None


def day_features(
    sessions_all: Sequence[date],
    bars: Mapping[date, Mapping[str, DailyBar]],
    day: date,
    diagnostics: DayDiagnostics,
) -> dict[str, list[Feature]]:
    """Breakout and pullback candidates of decision session ``day``, from D-1 data.

    Universe: complete KRX bars of the previous session. Ranked by its traded value
    (symbol ascending on ties); top ``TOP_N``. Breakout: top-N and close(D-1) strictly
    above every close of the ``BREAKOUT_LOOKBACK_SESSIONS`` sessions before D-1 (a top-N
    symbol with a missing lookback close is counted, not guessed). Pullback control:
    top-N with relative return ``rel <= 0``, where ``rel`` is the return of D-1
    (close/open - 1) minus the median return over the universe.
    """
    out: dict[str, list[Feature]] = {spec.LEG_BREAKOUT: [], spec.LEG_PULLBACK: []}
    index = sessions_all.index(day)
    if index == 0:
        return out
    prev = sessions_all[index - 1]
    prev_bars = {s: b for s, b in bars.get(prev, {}).items() if complete(b)}
    diagnostics.days += 1
    if not prev_bars:
        diagnostics.days_without_universe += 1
        return out
    returns = {s: b.close / b.open - Decimal(1) for s, b in prev_bars.items()}
    median_return = _median(list(returns.values()))
    ranked = sorted(prev_bars, key=lambda s: (-prev_bars[s].value, s))[: spec.TOP_N]
    lookback_start = index - 1 - spec.BREAKOUT_LOOKBACK_SESSIONS
    lookback = sessions_all[lookback_start : index - 1] if lookback_start >= 0 else ()
    for symbol in ranked:
        bar = prev_bars[symbol]
        feature = Feature(symbol, bar.close, bar.value)
        if returns[symbol] - median_return <= 0:
            out[spec.LEG_PULLBACK].append(feature)
        if len(lookback) < spec.BREAKOUT_LOOKBACK_SESSIONS:
            diagnostics.incomplete_history += 1
            continue
        closes = [bars.get(d, {}).get(symbol) for d in lookback]
        if any(c is None or c.close <= 0 for c in closes):
            diagnostics.incomplete_history += 1
            continue
        if bar.close > max(c.close for c in closes):  # type: ignore[union-attr]
            out[spec.LEG_BREAKOUT].append(feature)
    return out


# ---------------------------------------------------------------------------
# fills and net returns
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Fill:
    state: str
    gross: Decimal | None = None  # exit close / entry open - 1
    slippage: Decimal | None = None  # entry open / D-1 close - 1

    @property
    def filled(self) -> bool:
        return self.state == spec.FILL_OK

    def net(self, cost: Decimal) -> Decimal:
        assert self.gross is not None
        return self.gross - cost


def fill_candidate(
    sessions_all: Sequence[date],
    bars: Mapping[date, Mapping[str, DailyBar]],
    symbol: str,
    day: date,
    horizon: int,
    prev_close: Decimal,
) -> Fill:
    """Entry at the open of ``day``, exit at the close of session ``day + horizon``.

    A bar that is absent or untraded is never filled: the state records the gap.
    """
    entry_bar = bars.get(day, {}).get(symbol)
    if not complete(entry_bar):
        return Fill(spec.FILL_NO_ENTRY_BAR)
    exit_index = sessions_all.index(day) + horizon
    if exit_index >= len(sessions_all):
        return Fill(spec.FILL_NO_EXIT_BAR)
    exit_bar = bars.get(sessions_all[exit_index], {}).get(symbol)
    if not complete(exit_bar):
        return Fill(spec.FILL_NO_EXIT_BAR)
    gross = exit_bar.close / entry_bar.open - Decimal(1)  # type: ignore[union-attr]
    slippage = entry_bar.open / prev_close - Decimal(1)  # type: ignore[union-attr]
    return Fill(spec.FILL_OK, gross=gross, slippage=slippage)


# ---------------------------------------------------------------------------
# candidates
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Candidate:
    day: date
    symbol: str
    leg: str
    prev_value: Decimal
    hold_state: str
    held_kinds: tuple[str, ...]
    fills: dict[int, Fill] = field(default_factory=dict)

    def filled(self, horizon: int) -> bool:
        return self.hold_state != spec.STATE_NOT_COVERED and self.fills[horizon].filled


def build_candidates(inputs: V2Inputs) -> tuple[list[Candidate], DayDiagnostics]:
    """Every candidate of every window session, with its hold state and fills.

    A decision whose hold window is not fully collected is kept as ``not_collected``
    (counted, with no fills) and excluded from every arm.
    """
    sessions_all = list(inputs.sessions_all)
    diagnostics = DayDiagnostics()
    candidates: list[Candidate] = []
    for day in inputs.window_sessions:
        window = hold_window_days(sessions_all, day)
        if window is None:
            raise ValueError(f"lookback does not cover the hold window of {day}")
        features = day_features(sessions_all, inputs.bars, day, diagnostics)
        covered = all(d in inputs.collected_days for d in window)
        if not covered:
            diagnostics.not_covered_days += 1
        window_set = set(window)
        open_at = open_instant(day)
        for leg in spec.LEGS:
            for feature in features[leg]:
                if not covered:
                    candidates.append(
                        Candidate(
                            day,
                            feature.symbol,
                            leg,
                            feature.prev_value,
                            spec.STATE_NOT_COVERED,
                            (),
                        )
                    )
                    continue
                receipts = [
                    r
                    for r in inputs.receipts.get(feature.symbol, ())
                    if r.event_date in window_set
                ]
                state, kinds = hold_state(receipts, open_at)
                fills = {
                    h: fill_candidate(
                        sessions_all,
                        inputs.bars,
                        feature.symbol,
                        day,
                        h,
                        feature.prev_close,
                    )
                    for h in spec.HORIZONS_SESSIONS
                }
                candidates.append(
                    Candidate(
                        day,
                        feature.symbol,
                        leg,
                        feature.prev_value,
                        state,
                        kinds,
                        fills,
                    )
                )
    return candidates, diagnostics


# ---------------------------------------------------------------------------
# arms
# ---------------------------------------------------------------------------


def arms_for(
    candidates: Sequence[Candidate], horizon: int
) -> dict[str, list[Candidate]]:
    """A, B and C of one leg and one horizon, on filled covered candidates only."""
    filled = sorted(
        (c for c in candidates if c.filled(horizon)), key=lambda c: (c.day, c.symbol)
    )
    arm_b = [c for c in filled if c.hold_state != spec.STATE_HELD]
    removed: set[tuple[date, str]] = set()
    by_year: dict[int, list[Candidate]] = {}
    for c in filled:
        by_year.setdefault(c.day.year, []).append(c)
    for group in by_year.values():
        held_count = sum(1 for c in group if c.hold_state == spec.STATE_HELD)
        ranked = sorted(group, key=lambda c: (c.prev_value, c.symbol))
        for c in ranked[:held_count]:
            removed.add((c.day, c.symbol))
    arm_c = [c for c in filled if (c.day, c.symbol) not in removed]
    return {spec.ARM_A: filled, spec.ARM_B: arm_b, spec.ARM_C: arm_c}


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
        worst = min(worst, equity / peak - Decimal(1))
    return worst


def _daily_series(
    trades: Sequence[Candidate], horizon: int, cost: Decimal, sessions: Sequence[date]
) -> list[Decimal]:
    """Daily return of an arm, grouped by entry session (overlap is not modelled)."""
    entered: dict[date, list[Decimal]] = {}
    for c in trades:
        entered.setdefault(c.day, []).append(c.fills[horizon].net(cost))
    return [_mean(entered[d]) if d in entered else Decimal(0) for d in sessions]  # type: ignore[misc]


def _str(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def arm_metrics(
    trades: Sequence[Candidate],
    horizon: int,
    cost: Decimal,
    leg_candidate_count: int,
    sessions: Sequence[date],
) -> dict[str, Any]:
    nets = [c.fills[horizon].net(cost) for c in trades]
    top, bottom = _quartile_means(nets)
    slippage = [c.fills[horizon].slippage for c in trades]
    return {
        "n": len(trades),
        "entry_rate": (
            format(Decimal(len(trades)) / Decimal(leg_candidate_count), "f")
            if leg_candidate_count
            else None
        ),
        "median_net": _str(statistics.median(nets) if nets else None),
        "mean_net": _str(_mean(nets)),
        "share_positive": (
            format(Decimal(sum(1 for x in nets if x > 0)) / Decimal(len(nets)), "f")
            if nets
            else None
        ),
        "top25_mean_net": _str(top),
        "bottom25_mean_net": _str(bottom),
        "max_drawdown": _str(
            _max_drawdown(_daily_series(trades, horizon, cost, sessions))
        ),
        "mean_entry_slippage": _str(_mean([s for s in slippage if s is not None])),
    }


def _counts(items: Iterable[Candidate], key) -> dict[str, int]:
    out: dict[str, int] = {}
    for item in items:
        for k in key(item):
            out[k] = out.get(k, 0) + 1
    return dict(sorted(out.items()))


def _verdict(
    a: list[Candidate],
    b: list[Candidate],
    c: list[Candidate],
    skipped: list[Candidate],
    unknown_share: Decimal,
    horizon: int,
) -> str:
    if (
        len(a) < spec.MIN_FILLED_TRADES
        or len(skipped) < spec.MIN_SKIPPED_TRADES
        or unknown_share > spec.MAX_UNKNOWN_SHARE
    ):
        return "INSUFFICIENT"
    if not b or not c:
        return "FAIL"
    cost = spec.PRIMARY_COST
    nets_a = [x.fills[horizon].net(cost) for x in a]
    nets_b = [x.fills[horizon].net(cost) for x in b]
    nets_c = [x.fills[horizon].net(cost) for x in c]
    skipped_sum = sum((x.fills[horizon].net(cost) for x in skipped), Decimal(0))
    if (
        statistics.median(nets_b) > statistics.median(nets_a)
        and statistics.median(nets_b) > statistics.median(nets_c)
        and _mean(nets_b) > _mean(nets_c)  # type: ignore[operator]
        and skipped_sum < 0
    ):
        return "PASS"
    return "FAIL"


def leg_horizon_report(
    leg: str, horizon: int, candidates: Sequence[Candidate], sessions: Sequence[date]
) -> dict[str, Any]:
    """Arms, cost levels, skipped-set accounting, state counts and the verdict."""
    covered = [c for c in candidates if c.hold_state != spec.STATE_NOT_COVERED]
    arms = arms_for(covered, horizon)
    a, b, c = arms[spec.ARM_A], arms[spec.ARM_B], arms[spec.ARM_C]
    skipped = [x for x in a if x.hold_state == spec.STATE_HELD]
    unknown_share = (
        Decimal(sum(1 for x in a if x.hold_state in spec.UNKNOWN_STATES))
        / Decimal(len(a))
        if a
        else Decimal(1)
    )
    cost_levels: dict[str, Any] = {}
    for cost in spec.COST_LEVELS:
        skipped_nets = [x.fills[horizon].net(cost) for x in skipped]
        cost_levels[format(cost, "f")] = {
            "arms": {
                name: arm_metrics(trades, horizon, cost, len(covered), sessions)
                for name, trades in arms.items()
            },
            "skipped": {
                "n": len(skipped),
                "sum_net": _str(sum(skipped_nets, Decimal(0))),
                "losses_avoided": _str(
                    -sum((n for n in skipped_nets if n < 0), Decimal(0))
                ),
                "gains_missed": _str(
                    sum((n for n in skipped_nets if n > 0), Decimal(0))
                ),
            },
        }
    return {
        "leg": leg,
        "horizon_sessions": horizon,
        "candidates_covered": len(covered),
        "not_collected": sum(
            1 for x in candidates if x.hold_state == spec.STATE_NOT_COVERED
        ),
        "filled": len(a),
        "fill_states": _counts(covered, lambda x: (x.fills[horizon].state,)),
        "hold_states_filled": _counts(a, lambda x: (x.hold_state,)),
        "skipped_by_kind": _counts(skipped, lambda x: x.held_kinds),
        "unknown_share": str(unknown_share),
        "by_cost": cost_levels,
        "verdict": _verdict(a, b, c, skipped, unknown_share, horizon),
        "verdict_cost": format(spec.PRIMARY_COST, "f"),
    }


def run_study(inputs: V2Inputs) -> dict[str, Any]:
    """Whole study over the window: a report per leg and horizon, plus candidate rows."""
    candidates, diagnostics = build_candidates(inputs)
    sessions = inputs.window_sessions
    report: dict[str, Any] = {
        "spec_id": spec.SPEC_ID_V2,
        "window": [sessions[0].isoformat(), sessions[-1].isoformat()]
        if sessions
        else None,
        "sessions": len(sessions),
        "diagnostics": {
            "days": diagnostics.days,
            "days_without_universe": diagnostics.days_without_universe,
            "incomplete_history": diagnostics.incomplete_history,
            "not_covered_days": diagnostics.not_covered_days,
        },
        "legs": {},
    }
    for leg in spec.LEGS:
        leg_candidates = [c for c in candidates if c.leg == leg]
        report["legs"][leg] = {
            str(h): leg_horizon_report(leg, h, leg_candidates, sessions)
            for h in spec.HORIZONS_SESSIONS
        }
    report["candidate_rows"] = [
        {
            "day": c.day.isoformat(),
            "symbol": c.symbol,
            "leg": c.leg,
            "prev_value": str(c.prev_value),
            "hold_state": c.hold_state,
            "held_kinds": list(c.held_kinds),
            "fills": {
                str(h): {"state": f.state, "gross": _str(f.gross)}
                for h, f in c.fills.items()
            },
        }
        for c in candidates
    ]
    return report


__all__ = [
    "DailyBar",
    "V2Inputs",
    "Candidate",
    "Fill",
    "build_candidates",
    "arms_for",
    "hold_state",
    "leg_horizon_report",
    "run_study",
]
