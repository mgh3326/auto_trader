"""Calendar, signal schedule, daily simulation and metrics for hk 7339.

Timing (no look-ahead):
- A decision uses closes up to its signal session only.
- The signal session is the last trading day of the month (shift 0), or two
  trading days before it (shift 2, sensitivity).
- The trade happens at the close of the next trading session. Between trades
  the holdings drift with prices.
- Costs are charged on traded notional: ``bp / 10000 * sum |w_new - w_drift|``
  of the pre-trade value. The initial purchase of a window is charged too.

Windows start from cash on their first session and are truncated at their
last session, so a window never reads prices after its end.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

import numpy as np
import pandas as pd

from research.us_etf_taa.rules import AssetView, Weights

MONTHS_PER_YEAR = 12


@dataclass(frozen=True)
class Calendar:
    dates: pd.DatetimeIndex
    month_end_pos: dict[tuple[int, int], int]


@dataclass(frozen=True)
class Decision:
    """One rebalance decision: the signal session and the trade session after it."""

    month: tuple[int, int]
    signal_pos: int
    trade_pos: int


def build_calendar(dates: pd.DatetimeIndex) -> Calendar:
    if not dates.is_monotonic_increasing or dates.has_duplicates:
        raise ValueError("calendar dates must be strictly increasing")
    positions = pd.Series(np.arange(len(dates)), index=dates)
    last = positions.groupby([dates.year, dates.month]).max()
    return Calendar(
        dates=dates,
        month_end_pos={(int(y), int(m)): int(p) for (y, m), p in last.items()},
    )


def decision_schedule(calendar: Calendar, shift: int) -> list[Decision]:
    """Monthly decisions; ``shift`` is the number of sessions before month-end."""
    if shift < 0:
        raise ValueError("shift must be >= 0")
    out: list[Decision] = []
    for month in sorted(calendar.month_end_pos):
        signal = calendar.month_end_pos[month] - shift
        out.append(Decision(month=month, signal_pos=signal, trade_pos=signal + 1))
    return out


def _shift_month(month: tuple[int, int], months: int) -> tuple[int, int]:
    total = month[0] * 12 + (month[1] - 1) - months
    return total // 12, total % 12 + 1


def check_no_gaps(prices: pd.DataFrame, tickers: tuple[str, ...]) -> int | None:
    """Return the first position where all tickers have prices, checking no later NaN.

    Returns None if the tickers never all have prices. A NaN after the first
    full position is a data error, never filled.
    """
    frame = prices[list(tickers)]
    full = frame.notna().all(axis=1).to_numpy()
    if not full.any():
        return None
    first = int(np.argmax(full))
    if not full[first:].all():
        bad = frame.index[first:][~full[first:]][0]
        raise ValueError(f"missing price after inception for {tickers}: {bad.date()}")
    return first


def rule_rebalances(
    prices: pd.DataFrame,
    calendar: Calendar,
    tickers: tuple[str, ...],
    rule: object,
    shift: int,
) -> tuple[dict[int, Weights], list[dict[str, object]]]:
    """Target weights by trade position, plus an audit row per valid decision.

    A decision is valid when every ticker has a price at the signal session and
    at the 12 prior month-ends, all inside the inception-safe range. Earlier
    months are pre-inception and are skipped, not proxied.
    """
    first = check_no_gaps(prices, tickers)
    if first is None:
        return {}, []
    rebalances: dict[int, Weights] = {}
    audit: list[dict[str, object]] = []
    values = prices[list(tickers)].to_numpy()
    cols = {t: i for i, t in enumerate(tickers)}
    for decision in decision_schedule(calendar, shift):
        if decision.signal_pos < first or decision.trade_pos >= len(calendar.dates):
            continue
        back_positions: dict[int, int] = {}
        valid = True
        for k in range(1, 13):
            key = _shift_month(decision.month, k)
            pos = calendar.month_end_pos.get(key)
            if pos is None or pos < first:
                valid = False
                break
            back_positions[k] = pos
        if not valid:
            continue
        views = {
            t: AssetView(
                signal=float(values[decision.signal_pos, cols[t]]),
                month_end_back={
                    k: float(values[pos, cols[t]]) for k, pos in back_positions.items()
                },
            )
            for t in tickers
        }
        weights = rule(views)  # type: ignore[operator]
        total = sum(weights.values())
        if abs(total - 1.0) > 1e-9 or any(w < 0 for w in weights.values()):
            raise ValueError(f"invalid weights {weights} for {decision.month}")
        rebalances[decision.trade_pos] = weights
        audit.append(
            {
                "month": f"{decision.month[0]:04d}-{decision.month[1]:02d}",
                "signal_date": calendar.dates[decision.signal_pos].date().isoformat(),
                "trade_date": calendar.dates[decision.trade_pos].date().isoformat(),
                "weights": {t: round(w, 6) for t, w in sorted(weights.items())},
            }
        )
    return rebalances, audit


@dataclass(frozen=True)
class Run:
    nav: pd.Series  # daily NAV, base 1.0 before the first session's entry cost
    turnovers: list[float]  # traded fraction per non-initial rebalance
    start: pd.Timestamp
    end: pd.Timestamp


def simulate(
    prices: pd.DataFrame,
    calendar: Calendar,
    rebalances: Mapping[int, Weights],
    start_pos: int,
    end_pos: int,
    cost_bp: float,
) -> Run:
    """Daily share-based NAV from ``start_pos`` to ``end_pos`` (both inclusive)."""
    if start_pos > end_pos:
        raise ValueError("empty window")
    if not any(pos <= start_pos for pos in rebalances):
        raise ValueError("no decision in force at the window start")
    in_force = max(pos for pos in rebalances if pos <= start_pos)
    tickers = list(prices.columns)
    cols = {t: i for i, t in enumerate(tickers)}
    values = prices.to_numpy()
    cost_rate = cost_bp / 10000.0
    shares = np.zeros(len(tickers))
    cash = 1.0
    navs: list[float] = []
    turnovers: list[float] = []
    for pos in range(start_pos, end_pos + 1):
        px = values[pos]
        if pos == start_pos or pos in rebalances:
            target = rebalances[in_force] if pos == start_pos else rebalances[pos]
            value_pre = cash + float(shares @ px)
            if value_pre <= 0:
                raise ValueError("non-positive portfolio value")
            drift = shares * px / value_pre
            new = np.zeros(len(tickers))
            for ticker, weight in target.items():
                new[cols[ticker]] = weight
            traded = float(np.abs(new - drift).sum()) * value_pre
            cost = cost_rate * traded
            value_post = value_pre - cost
            shares = new * value_post / px
            cash = 0.0
            if pos != start_pos:
                turnovers.append(traded / value_pre)
        navs.append(cash + float(shares @ px))
    dates = calendar.dates[start_pos : end_pos + 1]
    return Run(
        nav=pd.Series(navs, index=dates, name="nav"),
        turnovers=turnovers,
        start=dates[0],
        end=dates[-1],
    )


def _max_drawdown(nav_with_base: np.ndarray) -> float:
    peak = np.maximum.accumulate(nav_with_base)
    return float((nav_with_base / peak - 1.0).min())


def summarize(run: Run) -> dict[str, object]:
    """CAGR, max drawdown, calendar-year table, worst year and turnover.

    Returns are measured from base 1.0 before the window's entry cost, so the
    entry cost is part of the result.
    """
    nav = run.nav
    values = np.concatenate([[1.0], nav.to_numpy()])
    years = (run.end - run.start).days / 365.25
    if years <= 0:
        raise ValueError("window too short")
    cagr = float(values[-1] ** (1.0 / years) - 1.0)
    year_end: dict[int, float] = {}
    for year, group in nav.groupby(nav.index.year):
        year_end[int(year)] = float(group.iloc[-1])
    yearly: dict[int, float] = {}
    previous = 1.0
    for year in sorted(year_end):
        yearly[year] = year_end[year] / previous - 1.0
        previous = year_end[year]
    first_year, last_year = min(year_end), max(year_end)
    worst_year = min(yearly, key=lambda y: yearly[y])
    turnover_annual = (
        float(np.mean(run.turnovers)) * MONTHS_PER_YEAR if run.turnovers else 0.0
    )
    return {
        "start": run.start.date().isoformat(),
        "end": run.end.date().isoformat(),
        "years": round(years, 4),
        "cagr": cagr,
        "total_return": float(values[-1] - 1.0),
        "max_drawdown": _max_drawdown(values),
        "worst_calendar_year": {
            "year": worst_year,
            "return": yearly[worst_year],
            "partial": worst_year in (first_year, last_year),
        },
        "calendar_years": {
            year: {"return": r, "partial": year in (first_year, last_year)}
            for year, r in yearly.items()
        },
        "turnover_annual": turnover_annual,
        "rebalances": len(run.turnovers),
    }
