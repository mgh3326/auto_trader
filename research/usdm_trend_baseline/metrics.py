"""Per-variant summaries: full window and per UTC calendar year (research only).

Returns are on capital that starts at 1.0 on the first day of the window. All
statistics use trading days only (after the warm-up), so pre-trade zeros do
not dilute Sharpe, drawdown or turnover.
"""

from __future__ import annotations

import math
from datetime import date, timedelta

import numpy as np

from .constants import ANNUALISATION_DAYS, WARMUP_DAYS
from .engine import VariantResult


def _day_date(start: date, index: int) -> date:
    return start + timedelta(days=index)


def _max_drawdown(equity: np.ndarray) -> float:
    if len(equity) == 0:
        return math.nan
    peak = np.maximum.accumulate(equity)
    return float(np.min(equity / peak - 1.0))


def _sharpe(daily: np.ndarray) -> float:
    if len(daily) < 2:
        return math.nan
    spread = float(np.std(daily, ddof=1))
    if spread == 0.0:
        return math.nan
    return float(np.mean(daily) / spread * math.sqrt(ANNUALISATION_DAYS))


def _funding_share(trade: float, funding: float) -> float:
    denominator = abs(trade) + abs(funding)
    if denominator == 0.0:
        return math.nan
    return funding / denominator


def _window_block(
    result: VariantResult,
    start: date,
    first: int,
    last: int,
    prev: int | None,
) -> dict:
    """Stats over day indices ``first..last`` inclusive (trading days only)."""
    equity = result.equity
    start_equity = 1.0 if prev is None else float(equity[prev])
    end_equity = float(equity[last])
    trading = slice(max(first, WARMUP_DAYS), last + 1)
    trade_end = float(result.trade_pnl[last])
    trade_start = 0.0 if prev is None else float(result.trade_pnl[prev])
    funding_end = float(result.funding[last])
    funding_start = 0.0 if prev is None else float(result.funding[prev])
    fee = float(result.fee[last]) - (0.0 if prev is None else float(result.fee[prev]))
    slip = float(result.slippage[last]) - (
        0.0 if prev is None else float(result.slippage[prev])
    )
    traded = float(result.traded_notional[last]) - (
        0.0 if prev is None else float(result.traded_notional[prev])
    )
    trade = trade_end - trade_start
    funding = funding_end - funding_start
    window_equity = equity[trading]
    window_days = len(window_equity)
    # shifted[t] is the equity at the end of day t - 1, with 1.0 before day 0.
    shifted = np.concatenate(([1.0], equity))
    previous_equity = shifted[trading.start : trading.stop]
    daily = (
        window_equity / previous_equity - 1.0
        if window_days
        else np.zeros(0, dtype=np.float64)
    )
    mean_equity = float(np.mean(window_equity)) if window_days else math.nan
    years = window_days / ANNUALISATION_DAYS
    return {
        "first_day": _day_date(start, first).isoformat(),
        "last_day": _day_date(start, last).isoformat(),
        "trading_days": window_days,
        "net_return": end_equity / start_equity - 1.0,
        "cagr": (end_equity / start_equity) ** (1.0 / years) - 1.0
        if years > 0 and end_equity > 0 and start_equity > 0
        else math.nan,
        "sharpe_daily_annualised": _sharpe(daily),
        "max_drawdown": _max_drawdown(
            np.concatenate(([start_equity], equity[first : last + 1]))
        ),
        "trade_pnl": trade,
        "funding": funding,
        "fee": fee,
        "slippage": slip,
        "turnover_notional_over_mean_equity": traded / mean_equity
        if mean_equity and mean_equity > 0
        else math.nan,
        "funding_share_of_abs_pnl": _funding_share(trade, funding),
    }


def summarize(result: VariantResult, start: date) -> dict:
    """Full-window block, per-year blocks and per-symbol attribution."""
    days = len(result.equity)
    full = _window_block(result, start, 0, days - 1, None)
    years: dict[int, list[int]] = {}
    for index in range(days):
        years.setdefault(_day_date(start, index).year, []).append(index)
    by_year = {}
    for year, indices in sorted(years.items()):
        first, last = indices[0], indices[-1]
        prev = first - 1 if first > 0 else None
        by_year[str(year)] = _window_block(result, start, first, last, prev)
    per_symbol = {}
    for symbol in result.symbol_trade_pnl:
        trade = float(result.symbol_trade_pnl[symbol][-1])
        funding = float(result.symbol_funding[symbol][-1])
        per_symbol[symbol] = {
            "trade_pnl": trade,
            "funding": funding,
            "funding_share_of_abs_pnl": _funding_share(trade, funding),
        }
    return {
        "variant": result.variant,
        "full": full,
        "by_year": by_year,
        "per_symbol": per_symbol,
        "unverified_decisions": result.unverified_decisions,
        "events": len(result.events),
    }
