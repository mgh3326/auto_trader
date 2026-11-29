"""Pure ORB rule engine: 1-minute bars in, per-day and per-symbol results out.

Rule (hk 7197, fixed; do not tune):

- H is the highest high of the 09:30-09:34 ET bars.
- A signal is a bar starting 09:35-09:58 ET whose close is strictly above H for
  N consecutive bars, N in {1, 2}. A close at or below H resets the run.
- Entry is at the open of the next bar (at the latest 09:59). Exit is at the open
  of the 10:00 ET bar. At most one trade per symbol per day.
- A day lacking any of the 31 bars 09:30-10:00 (or with a duplicated minute, or a
  non-positive price in those bars) is incomplete and unscored. A complete day
  with no signal is a no-trade day.
- Costs are 0, 10 and 25 bp round trip, subtracted per trade.

No I/O. Prices are ``Decimal``; floats are rejected by construction.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Literal
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
RULE_VERSION = "orb-1bar-vs-2bar/v1"
COSTS_BP: tuple[int, ...] = (0, 10, 25)
N_VALUES: tuple[int, ...] = (1, 2)

# Minutes since local midnight, ET.
WINDOW_MINUTES: tuple[int, ...] = tuple(range(9 * 60 + 30, 10 * 60 + 1))  # 09:30..10:00
OPENING_MINUTES: tuple[int, ...] = tuple(
    range(9 * 60 + 30, 9 * 60 + 35)
)  # 09:30..09:34
SIGNAL_MINUTES: tuple[int, ...] = tuple(range(9 * 60 + 35, 9 * 60 + 59))  # 09:35..09:58
EXIT_MINUTE = 10 * 60  # 10:00

INCOMPLETE_MISSING = "missing_bars"
INCOMPLETE_DUPLICATE = "duplicate_bars"
INCOMPLETE_INVALID_PRICE = "invalid_price"

_BP = Decimal(10000)


@dataclass(frozen=True)
class Bar:
    """One 1-minute bar. ``start`` is the bar start time and must be tz-aware."""

    start: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal | None = None

    def __post_init__(self) -> None:
        if self.start.tzinfo is None or self.start.utcoffset() is None:
            raise ValueError("bar start must be timezone-aware")
        if self.start.second or self.start.microsecond:
            raise ValueError("bar start must be on a whole minute")
        for name in ("open", "high", "low", "close"):
            if not isinstance(getattr(self, name), Decimal):
                raise TypeError(f"bar {name} must be a Decimal")
        if self.volume is not None and not isinstance(self.volume, Decimal):
            raise TypeError("bar volume must be a Decimal or None")


@dataclass(frozen=True)
class Trade:
    session_date: date
    signal_time: str  # ET bar start of the signal bar, HH:MM
    entry_time: str  # ET bar start of the entry bar (signal + 1 minute), HH:MM
    entry_price: Decimal
    exit_time: str  # always 10:00 ET
    exit_price: Decimal
    gross_bp: Decimal
    quote_evidence: Mapping[str, object] | None = None


@dataclass(frozen=True)
class DayOutcome:
    session_date: date
    status: Literal["trade", "no_trade", "incomplete"]
    incomplete_reason: str | None
    opening_high: Decimal | None
    trade: Trade | None


@dataclass(frozen=True)
class CostStats:
    cost_bp: int
    total_bp: Decimal
    mean_bp: Decimal | None
    win_rate: Decimal | None
    max_drawdown_bp: Decimal


@dataclass(frozen=True)
class SymbolRuleResult:
    symbol: str
    n: int
    sessions: int
    scored_days: int
    trade_days: int
    no_trade_days: int
    incomplete_days: int
    incomplete: tuple[tuple[date, str], ...]
    trades: tuple[Trade, ...]
    costs: tuple[CostStats, ...]


def _minute_of(bar: Bar) -> tuple[date, int]:
    local = bar.start.astimezone(ET)
    return local.date(), local.hour * 60 + local.minute


def _index_window(session_date: date, bars: Sequence[Bar]) -> dict[int, list[Bar]]:
    by_minute: dict[int, list[Bar]] = {}
    window = set(WINDOW_MINUTES)
    for bar in bars:
        day, minute = _minute_of(bar)
        if day != session_date or minute not in window:
            continue
        by_minute.setdefault(minute, []).append(bar)
    return by_minute


def _incomplete_reason(
    by_minute: Mapping[int, list[Bar]], required: Sequence[int] = WINDOW_MINUTES
) -> str | None:
    if any(len(found) > 1 for found in by_minute.values()):
        return INCOMPLETE_DUPLICATE
    if any(minute not in by_minute for minute in required):
        return INCOMPLETE_MISSING
    for minute in required:
        bar = by_minute[minute][0]
        prices = (bar.open, bar.high, bar.low, bar.close)
        if (
            any(not price.is_finite() or price <= 0 for price in prices)
            or bar.high < bar.low
        ):
            return INCOMPLETE_INVALID_PRICE
    return None


def session_completeness(session_date: date, bars: Sequence[Bar]) -> str | None:
    """Return the operational completeness reason without evaluating signals."""
    return _incomplete_reason(_index_window(session_date, bars))


def _fmt_minute(minute: int) -> str:
    return f"{minute // 60:02d}:{minute % 60:02d}"


def _first_breakout(
    by_minute: Mapping[int, list[Bar]],
    opening_high: Decimal,
    n: int,
    signal_minutes: Sequence[int],
) -> int | None:
    run = 0
    for minute in signal_minutes:
        close = by_minute[minute][0].close
        run = run + 1 if close > opening_high else 0
        if run >= n:
            return minute
    return None


def opening_range_signal(
    session_date: date, closed_bars: Sequence[Bar], n: int
) -> Bar | None:
    """Return the first breakout in a complete prefix of already closed bars."""
    by_minute = _index_window(session_date, closed_bars)
    minutes = tuple(m for m in SIGNAL_MINUTES if m <= max(by_minute, default=0))
    if not minutes or _incomplete_reason(by_minute, (*OPENING_MINUTES, *minutes)):
        return None
    opening_high = max(by_minute[m][0].high for m in OPENING_MINUTES)
    signal_minute = _first_breakout(by_minute, opening_high, n, minutes)
    return by_minute[signal_minute][0] if signal_minute is not None else None


def evaluate_day(
    session_date: date,
    bars: Sequence[Bar],
    n_values: Sequence[int] = N_VALUES,
) -> dict[int, DayOutcome]:
    """Evaluate one session for every N. Bars from other dates are ignored."""
    by_minute = _index_window(session_date, bars)
    reason = _incomplete_reason(by_minute)
    if reason is not None:
        return {
            n: DayOutcome(session_date, "incomplete", reason, None, None)
            for n in n_values
        }

    opening_high = max(by_minute[m][0].high for m in OPENING_MINUTES)
    exit_bar = by_minute[EXIT_MINUTE][0]

    outcomes: dict[int, DayOutcome] = {}
    for n in n_values:
        signal_minute = _first_breakout(by_minute, opening_high, n, SIGNAL_MINUTES)
        if signal_minute is None:
            outcomes[n] = DayOutcome(session_date, "no_trade", None, opening_high, None)
            continue
        entry_bar = by_minute[signal_minute + 1][0]
        gross_bp = (exit_bar.open - entry_bar.open) / entry_bar.open * _BP
        trade = Trade(
            session_date=session_date,
            signal_time=_fmt_minute(signal_minute),
            entry_time=_fmt_minute(signal_minute + 1),
            entry_price=entry_bar.open,
            exit_time=_fmt_minute(EXIT_MINUTE),
            exit_price=exit_bar.open,
            gross_bp=gross_bp,
        )
        outcomes[n] = DayOutcome(session_date, "trade", None, opening_high, trade)
    return outcomes


def _cost_stats(trades: Sequence[Trade], cost_bp: int) -> CostStats:
    nets = [trade.gross_bp - cost_bp for trade in trades]
    total = sum(nets, Decimal(0))
    count = len(nets)
    mean = total / count if count else None
    win_rate = Decimal(sum(1 for net in nets if net > 0)) / count if count else None
    peak = Decimal(0)
    cumulative = Decimal(0)
    max_drawdown = Decimal(0)
    for net in nets:
        cumulative += net
        peak = max(peak, cumulative)
        max_drawdown = max(max_drawdown, peak - cumulative)
    return CostStats(
        cost_bp=cost_bp,
        total_bp=total,
        mean_bp=mean,
        win_rate=win_rate,
        max_drawdown_bp=max_drawdown,
    )


def summarize(symbol: str, n: int, outcomes: Sequence[DayOutcome]) -> SymbolRuleResult:
    """Aggregate ordered per-day outcomes for one symbol and one N."""
    ordered = sorted(outcomes, key=lambda outcome: outcome.session_date)
    trades = tuple(o.trade for o in ordered if o.trade is not None)
    trade_days = len(trades)
    no_trade_days = sum(1 for o in ordered if o.status == "no_trade")
    incomplete = tuple(
        (o.session_date, o.incomplete_reason or "")
        for o in ordered
        if o.status == "incomplete"
    )
    return SymbolRuleResult(
        symbol=symbol,
        n=n,
        sessions=len(ordered),
        scored_days=trade_days + no_trade_days,
        trade_days=trade_days,
        no_trade_days=no_trade_days,
        incomplete_days=len(incomplete),
        incomplete=incomplete,
        trades=trades,
        costs=tuple(_cost_stats(trades, cost) for cost in COSTS_BP),
    )


def replay_symbol(
    symbol: str,
    sessions: Sequence[date],
    bars_by_day: Mapping[date, Sequence[Bar]],
    n_values: Sequence[int] = N_VALUES,
) -> dict[int, SymbolRuleResult]:
    """Run the rule for one symbol over ordered sessions; missing days are incomplete."""
    ordered = sorted(sessions)
    if len(set(ordered)) != len(ordered):
        raise ValueError("sessions must be unique")
    per_day = {
        day: evaluate_day(day, bars_by_day.get(day, ()), n_values) for day in ordered
    }
    return {
        n: summarize(symbol, n, [per_day[day][n] for day in ordered]) for n in n_values
    }
