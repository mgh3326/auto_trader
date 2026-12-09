"""KR settled daily bars, with session gaps excluded from lookback windows."""

from bisect import bisect_left, bisect_right
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from statistics import mean, stdev
from typing import Any

import pandas as pd

from app.services.technical_math import calculate_bollinger, calculate_rsi

from .catalog import Value
from .financials import ratio

BAR_METRICS = frozenset(
    {
        "price",
        "ret_1d",
        "ret_5d",
        "up_streak_days",
        "week_high_age",
        "turnover",
        "w52_pos",
        "rs_rank",
        "rsi",
        "disparity",
        "boll_pctb",
        "vol_ratio",
        "vol",
        "vol_60",
        "sig_ma_aligned",
        "sig_high52",
        "rs_5",
        "rs_20",
        "rs_50",
        "rs_100",
        "rs_200",
    }
)


def technical_metrics(
    bars: Sequence[Mapping[str, Any]],
    sessions: Sequence[date],
    metrics: set[str],
    *,
    market_cap: Decimal | None = None,
) -> dict[str, Value]:
    by_date = {row["session_date"]: row for row in bars}
    trail = []
    for day in reversed(sessions):
        row = by_date.get(day)
        if row is None or row["close"] is None or row["close"] <= 0:
            break
        trail.append(row)
    if not trail:
        return {}
    trail.reverse()
    closes = [row["close"] for row in trail]
    price = closes[-1]
    out: dict[str, Value] = {"price": price}
    for periods in (1, 5, 20, 50, 100, 200):
        if len(closes) > periods:
            change = price / closes[-1 - periods] - 1
            out["ret_1d" if periods == 1 else f"rs_{periods}"] = (
                change * 100 if periods == 1 else change
            )

    for periods in (63, 126, 252):
        key = f"rs_{periods}"
        if key in metrics and len(closes) > periods:
            out[key] = price / closes[-1 - periods] - 1
    if len(closes) > 5:
        out["ret_5d"] = (price / closes[-6] - 1) * 100
        streak = 0
        for prior, current in zip(
            reversed(closes[:-1]), reversed(closes[1:]), strict=True
        ):
            if current <= prior:
                break
            streak += 1
        out["up_streak_days"] = Decimal(streak)
    if len(closes) >= 252:
        window = closes[-252:]
        low, high = min(window), max(window)
        if high > low:
            out["w52_pos"] = (price - low) / (high - low) * 100
        highs = [row["high"] for row in reversed(trail[-252:])]
        if None not in highs:
            out["week_high_age"] = Decimal(highs.index(max(highs)))
    if len(closes) >= 253:
        highs = [row["high"] for row in trail[-253:]]
        if None not in highs:
            out["sig_high52"] = highs[-1] > max(highs[:-1])
    if len(closes) >= 120:
        sma = [mean(closes[-window:]) for window in (5, 20, 60, 120)]
        out["sig_ma_aligned"] = price > sma[0] > sma[1] > sma[2] > sma[3]
    if len(closes) >= 20:
        out["disparity"] = price / mean(closes[-20:]) * 100
    if len(closes) >= 21:
        volumes = [row["volume"] for row in trail[-21:]]
        if None not in volumes:
            volume_ratio = ratio(Decimal(volumes[-1]), mean(map(Decimal, volumes[:-1])))
            if volume_ratio is not None:
                out["vol_ratio"] = volume_ratio

    if "turnover" in metrics and len(closes) >= 20:
        recent = trail[-20:]
        if all(row["volume"] is not None for row in recent):
            turnover = ratio(
                mean(row["close"] * row["volume"] for row in recent), market_cap
            )
            if turnover is not None:
                out["turnover"] = turnover * 100

    for name, periods in (("vol", 252), ("vol_60", 60)):
        if (name in metrics or (periods == 252 and "sharpe_252" in metrics)) and len(
            closes
        ) > periods:
            recent = closes[-periods - 1 :]
            returns = [
                next_close / close - 1
                for close, next_close in zip(recent[:-1], recent[1:], strict=True)
            ]
            sigma = stdev(returns)
            if name in metrics:
                out[name] = sigma * 100
            if periods == 252 and "sharpe_252" in metrics and sigma > 0:
                out["sharpe_252"] = mean(returns) / sigma

    if metrics & {"rsi", "boll_pctb"}:
        close_series = pd.Series(closes, dtype=float)
        if "rsi" in metrics:
            rsi = calculate_rsi(close_series)["14"]
            if rsi is not None:
                out["rsi"] = Decimal(str(rsi))
        if "boll_pctb" in metrics:
            bands = calculate_bollinger(close_series)
            upper, lower = bands["upper"], bands["lower"]
            if upper is not None and lower is not None and upper > lower:
                out["boll_pctb"] = Decimal(
                    str((float(price) - lower) / (upper - lower))
                )
    return out


def add_rs_rank(universe: dict[str, dict[str, Value]]) -> None:
    scores = sorted(
        values["rs_200"] for values in universe.values() if "rs_200" in values
    )
    if len(scores) < 2:
        return
    for values in universe.values():
        if "rs_200" in values:
            score = values["rs_200"]
            midpoint = (
                Decimal(bisect_left(scores, score) + bisect_right(scores, score) - 1)
                / 2
            )
            values["rs_rank"] = midpoint * 100 / (len(scores) - 1)
