"""Pure evaluation of the three KR confirmed signals (hk 8600).

No database, network, clock or broker access. The caller loads settled daily
bars and the KRX session list and passes them in; this module decides, for every
symbol and signal, either a stage (or no signal) or a **closed undeterminable
reason**. A symbol that cannot be judged is never reported as "no signal".

Thresholds come from ``definitions`` (versioned data). Every function takes the
params of one definition so an older version can be re-run unchanged.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from calendar import monthrange
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from app.services.halt_detection import HaltBar, classify_bars
from app.services.kr_signals.definitions import (
    HIGH52,
    RS,
    SIGNALS,
    STAGES,
    UNDETERMINABLE_REASONS,
    VOL,
    Definition,
    decimal_param,
)

ONE = Decimal(1)
_PCT_QUANT = Decimal("0.000001")
_RATIO_QUANT = Decimal("0.0001")
_BLEND_QUANT = Decimal("0.00000001")
#: Sessions of bars fed to the halted-suspect check.
HALT_LOOKBACK = 5


@dataclass(frozen=True)
class Bar:
    """One KRX daily bar for one session, as the caller loaded it."""

    session: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    #: Latest write of the bar (or of the official close when it replaced it).
    ingested_at: datetime | None = None
    #: True when the latest write falls on a KST date after the session.
    settled: bool = True
    close_source: str = "kr_candles_1d"
    received_at: datetime | None = None
    official_close_conflict: bool = False


@dataclass(frozen=True)
class SymbolInput:
    symbol: str
    bars: Mapping[date, Bar]
    suspended: bool = False
    delisted: bool = False


@dataclass(frozen=True)
class Outcome:
    """One symbol's result for one signal.

    ``reason`` set means undeterminable (``stage`` and ``values`` are None).
    ``reason`` None and ``stage`` None means checked, no signal.
    """

    signal: str
    reason: str | None = None
    stage: str | None = None
    values: dict[str, Any] | None = None
    blend: Decimal | None = field(default=None, compare=False)


@dataclass(frozen=True)
class Event:
    symbol: str
    signal: str
    stage: str
    values: dict[str, Any]


@dataclass(frozen=True)
class SessionResult:
    session_date: date
    events: tuple[Event, ...]
    counts: dict[str, Any]
    #: signal -> reason -> sorted symbols
    undeterminable: dict[str, dict[str, list[str]]]
    input_basis_at: datetime | None
    last_good_receipt_at: datetime | None


def _dec(value: Decimal) -> str:
    """Exact, exponent-free string of a Decimal."""
    return format(value, "f")


def _quant(value: Decimal, quantum: Decimal) -> str:
    return _dec(value.quantize(quantum, rounding=ROUND_HALF_UP))


def window_problem(
    bars: Mapping[date, Bar], needed: Sequence[date], first_bar: date | None
) -> str | None:
    """Closed reason the ``needed`` sessions cannot all be used, or None.

    A session before the symbol's first stored bar is a short history. Any other
    absent session is a missing bar. Bars that exist but were not settled, or are
    nonsensical, are reported after the presence check.
    """
    missing = [day for day in needed if day not in bars]
    if missing:
        if first_bar is None or all(day < first_bar for day in missing):
            return "insufficient_history"
        return "missing_session_bar"
    if not all(bars[day].settled for day in needed):
        return "unsettled_bar"
    for day in needed:
        bar = bars[day]
        if bar.official_close_conflict:
            return "official_close_conflict"
        if (
            bar.close <= 0
            or bar.high <= 0
            or bar.low <= 0
            or bar.high < bar.low
            or bar.volume < 0
        ):
            return "invalid_bar"
    return None


def _halted(bars: Mapping[date, Bar], sessions: Sequence[date]) -> bool:
    recent = [bars[d] for d in sessions[-HALT_LOOKBACK:]]
    halt_bars = [
        HaltBar(
            close=bar.close,
            high=bar.high,
            low=bar.low,
            volume=bar.volume,
            open=bar.open,
        )
        for bar in recent
    ]
    return classify_bars(halt_bars).suspected


def _precheck(inp: SymbolInput, day: date) -> str | None:
    """Reasons that apply to every signal of a symbol with no signal-session bar."""
    if day in inp.bars:
        return None
    if inp.delisted:
        return "delisted"
    if inp.suspended:
        return "trading_suspended"
    return None


def _short_closed_history(
    inp: SymbolInput, sessions: Sequence[date], params: Mapping[str, Any]
) -> bool:
    minimum = int(params.get("minimum_closed_sessions", 0))
    return (
        bool(minimum)
        and sum(
            bar.settled
            for session in sessions
            if (bar := inp.bars.get(session)) is not None
        )
        < minimum
    )


def evaluate_high52(
    inp: SymbolInput, sessions: Sequence[date], definition: Definition
) -> Outcome:
    params = definition.params
    window_n = int(params["window_sessions"])
    near = decimal_param(params, "near_pct")
    breakout_pct = decimal_param(params, "breakout_pct")
    breakout_days = int(params["breakout_recent_sessions"])
    day = sessions[-1]
    early = _precheck(inp, day)
    if early is not None:
        return Outcome(HIGH52, reason=early)
    if _short_closed_history(inp, sessions, params):
        return Outcome(HIGH52, reason="insufficient_history")
    first_bar = min(inp.bars) if inp.bars else None
    if first_bar is None:
        return Outcome(HIGH52, reason="insufficient_history")
    available = sessions[bisect_left(sessions, first_bar) :]
    if len(available) < int(params["minimum_sessions"]):
        return Outcome(HIGH52, reason="insufficient_history")
    needed = available[-(window_n + breakout_days) :]
    problem = window_problem(inp.bars, needed, first_bar)
    if problem is not None:
        return Outcome(HIGH52, reason=problem)
    if _halted(inp.bars, sessions):
        return Outcome(HIGH52, reason="halted_suspect")
    highs = [inp.bars[d].high for d in needed]
    window = highs[-window_n:]
    window_high = max(window)
    last_index = max(i for i, high in enumerate(window) if high == window_high)
    days_since = len(window) - 1 - last_index
    close = inp.bars[day].close
    pct = close / window_high - ONE
    stage: str | None = None
    if -breakout_pct <= pct <= 0:
        for index in range(len(highs) - 1, len(highs) - breakout_days - 1, -1):
            prior = highs[max(0, index - window_n) : index]
            if highs[index] == window_high and highs[index] > max(prior):
                stage = "breakout"
                break
    if stage is None and -near <= pct <= 0:
        stage = "near"
    values = {
        "close": _dec(close),
        "close_source": inp.bars[day].close_source,
        "high_window": _dec(window_high),
        "pct": _quant(pct, _PCT_QUANT),
        "days_since_high": days_since,
        "window_sessions": len(window),
    }
    return Outcome(HIGH52, stage=stage, values=values)


def evaluate_vol(
    inp: SymbolInput, sessions: Sequence[date], definition: Definition
) -> Outcome:
    params = definition.params
    base_n = int(params["baseline_sessions"])
    surge = decimal_param(params, "surge_ratio")
    near_n = int(params["near_high_sessions"])
    near_fraction = decimal_param(params, "near_high_fraction")
    day = sessions[-1]
    early = _precheck(inp, day)
    if early is not None:
        return Outcome(VOL, reason=early)
    span = max(base_n + 1, near_n + 1, HALT_LOOKBACK)
    needed = sessions[-span:]
    first_bar = min(inp.bars) if inp.bars else None
    if len(needed) < span:
        return Outcome(VOL, reason="insufficient_history")
    problem = window_problem(inp.bars, needed, first_bar)
    if problem is not None:
        return Outcome(VOL, reason=problem)
    if _halted(inp.bars, sessions):
        return Outcome(VOL, reason="halted_suspect")
    today = inp.bars[day]
    baseline = [inp.bars[d].volume for d in sessions[-(base_n + 1) : -1]]
    average = sum(baseline, Decimal(0)) / Decimal(base_n)
    if today.volume <= 0 or average <= 0:
        return Outcome(VOL, reason="no_volume")
    ratio = today.volume / average
    prior_high = max(inp.bars[d].high for d in sessions[-(near_n + 1) : -1])
    near_high = today.close >= near_fraction * today.high
    new_high = today.high > prior_high
    stage: str | None = None
    if ratio >= surge:
        breakout = near_high and (new_high or not params["require_new_high"])
        stage = "breakout" if breakout else "surge"
    values = {
        "close": _dec(today.close),
        "close_source": today.close_source,
        "volume": _dec(today.volume),
        "avg_volume": _quant(average, Decimal("0.01")),
        "ratio": _quant(ratio, _RATIO_QUANT),
        "near_high": near_high,
        "new_high": new_high,
        "prior_high": _dec(prior_high),
        "baseline_sessions": base_n,
    }
    return Outcome(VOL, stage=stage, values=values)


def rs_anchor_dates(day: date, horizon_months: Sequence[int]) -> list[date]:
    dates = []
    for months in horizon_months:
        year, month_index = divmod(day.year * 12 + day.month - 1 - months, 12)
        month = month_index + 1
        dates.append(date(year, month, min(day.day, monthrange(year, month)[1])))
    return dates


def evaluate_rs_blend(
    inp: SymbolInput, sessions: Sequence[date], definition: Definition
) -> Outcome:
    """The blend of one symbol; the percentile needs the whole universe."""
    params = definition.params
    horizons = [int(h) for h in params["horizon_months"]]
    weights = [Decimal(str(w)) for w in params["weights"]]
    day = sessions[-1]
    early = _precheck(inp, day)
    if early is not None:
        return Outcome(RS, reason=early)
    if _short_closed_history(inp, sessions, params):
        return Outcome(RS, reason="insufficient_history")
    anchor_indexes = [
        bisect_right(sessions, target) - 1 for target in rs_anchor_dates(day, horizons)
    ]
    if min(anchor_indexes) < 0:
        return Outcome(RS, reason="insufficient_history")
    anchors = [sessions[index] for index in anchor_indexes]
    needed = [*anchors, *sessions[-HALT_LOOKBACK:]]
    first_bar = min(inp.bars) if inp.bars else None
    problem = window_problem(inp.bars, needed, first_bar)
    if problem is not None:
        return Outcome(RS, reason=problem)
    if _halted(inp.bars, sessions):
        return Outcome(RS, reason="halted_suspect")
    close = inp.bars[day].close
    returns = {
        str(h): close / inp.bars[a].close - ONE
        for h, a in zip(horizons, anchors, strict=True)
    }
    blend = sum(
        (w * returns[str(h)] for w, h in zip(weights, horizons, strict=True)),
        Decimal(0),
    )
    values = {
        "close": _dec(close),
        "close_source": inp.bars[day].close_source,
        "blend": _quant(blend, _BLEND_QUANT),
        "returns": {h: _quant(r, _PCT_QUANT) for h, r in returns.items()},
    }
    return Outcome(RS, stage=None, values=values, blend=blend)


def assign_percentiles(
    blends: Mapping[str, Decimal],
) -> dict[str, int]:
    """Mid-rank percentile 1..99 of each blend among all judged symbols."""
    ordered = sorted(blends.values())
    n = len(ordered)
    if n == 0:
        return {}
    first_index: dict[Decimal, int] = {}
    count: Counter[Decimal] = Counter(ordered)
    for index, value in enumerate(ordered):
        first_index.setdefault(value, index)
    result: dict[str, int] = {}
    for symbol, value in blends.items():
        below = first_index[value]
        mid = (Decimal(below) + Decimal(count[value]) / 2) / Decimal(n) * 100
        percentile = int(mid.quantize(ONE, rounding=ROUND_HALF_UP))
        result[symbol] = min(99, max(1, percentile))
    return result


def compute_session(
    universe: Sequence[SymbolInput],
    sessions: Sequence[date],
    definitions: Mapping[str, Definition],
) -> SessionResult:
    """Judge every symbol of the universe for every signal of ``definitions``.

    ``sessions`` ascends and ends at the signal session.
    """
    day = sessions[-1]
    events: list[Event] = []
    checked: dict[str, int] = dict.fromkeys(SIGNALS, 0)
    signaled: dict[str, Counter[str]] = {s: Counter() for s in SIGNALS}
    undeterminable: dict[str, dict[str, list[str]]] = {
        s: defaultdict(list) for s in SIGNALS
    }
    rs_outcomes: dict[str, Outcome] = {}
    receipts: list[datetime] = []
    for inp in universe:
        today = inp.bars.get(day)
        if (
            today is not None
            and today.settled
            and not today.official_close_conflict
            and today.received_at is not None
        ):
            receipts.append(today.received_at)
        for signal, evaluate in (
            (HIGH52, evaluate_high52),
            (VOL, evaluate_vol),
        ):
            outcome = evaluate(inp, sessions, definitions[signal])
            if outcome.reason is not None:
                undeterminable[signal][outcome.reason].append(inp.symbol)
                continue
            checked[signal] += 1
            if outcome.stage is not None and outcome.values is not None:
                signaled[signal][outcome.stage] += 1
                events.append(Event(inp.symbol, signal, outcome.stage, outcome.values))
        rs_outcome = evaluate_rs_blend(inp, sessions, definitions[RS])
        if rs_outcome.reason is not None:
            undeterminable[RS][rs_outcome.reason].append(inp.symbol)
        else:
            rs_outcomes[inp.symbol] = rs_outcome
    rs_def = definitions[RS]
    leader_at = int(rs_def.params["leader_percentile"])
    percentiles = assign_percentiles(
        {s: o.blend for s, o in rs_outcomes.items() if o.blend is not None}
    )
    checked[RS] = len(rs_outcomes)
    for symbol, outcome in rs_outcomes.items():
        percentile = percentiles[symbol]
        if percentile >= leader_at and outcome.values is not None:
            values = dict(outcome.values)
            values["percentile"] = percentile
            values["universe"] = len(rs_outcomes)
            signaled[RS]["leader"] += 1
            events.append(Event(symbol, RS, "leader", values))
    # Stable order: signal, stage, symbol.
    order = {s: i for i, s in enumerate(SIGNALS)}
    events.sort(key=lambda e: (order[e.signal], e.stage, e.symbol))
    counts: dict[str, Any] = {"universe": len(universe)}
    for signal in SIGNALS:
        counts[signal] = {
            "checked": checked[signal],
            "signaled": {
                stage: signaled[signal].get(stage, 0) for stage in STAGES[signal]
            },
            "undeterminable": {
                reason: len(undeterminable[signal][reason])
                for reason in UNDETERMINABLE_REASONS
                if undeterminable[signal].get(reason)
            },
        }
    sorted_undeterminable = {
        signal: {
            reason: sorted(symbols)
            for reason, symbols in undeterminable[signal].items()
        }
        for signal in SIGNALS
    }
    in_window = frozenset(sessions)
    window_stamps = [
        bar.ingested_at
        for inp in universe
        for d, bar in inp.bars.items()
        if d in in_window and bar.settled and bar.ingested_at is not None
    ]
    return SessionResult(
        session_date=day,
        events=tuple(events),
        counts=counts,
        undeterminable=sorted_undeterminable,
        input_basis_at=max(window_stamps) if window_stamps else None,
        last_good_receipt_at=max(receipts) if receipts else None,
    )
