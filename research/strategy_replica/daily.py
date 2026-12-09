"""Long/cash moving-average crossover, signalled on the close."""

from dataclasses import dataclass

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class Crossover:
    nav: pd.Series
    buys: int
    sells: int


def crossover(
    bars: pd.DataFrame, fast: int, slow: int, fee: float
) -> Crossover:
    """Trade at the next bar's open, mark at close and charge each executed side.

    Open and close must use the same adjustment basis. Start flat and require
    two valid observations for a crossover. Equality alone leaves exposure
    unchanged. A signal on the final bar cannot execute in this window.
    """
    prices = bars[["open", "close"]]
    if (
        prices.empty
        or not prices.index.is_monotonic_increasing
        or prices.index.has_duplicates
        or not np.isfinite(prices.to_numpy()).all()
        or (prices <= 0).any().any()
        or not (1 <= fast < slow and 0 <= fee < 1)
    ):
        raise ValueError("invalid crossover input")
    close = prices["close"]
    spread = close.rolling(fast).mean() - close.rolling(slow).mean()
    prior = spread.shift()
    entry = ((prior <= 0) & (spread > 0)).shift(fill_value=False)
    exit_ = ((prior >= 0) & (spread < 0)).shift(fill_value=False)
    cash, shares = 1.0, 0.0
    buys = sells = 0
    nav = []
    for (opening, closing), buy, sell in zip(
        prices.itertuples(index=False, name=None), entry, exit_, strict=True
    ):
        if buy and shares == 0:
            shares, cash = cash / (opening * (1 + fee)), 0.0
            buys += 1
        if sell and shares:
            cash, shares = shares * opening * (1 - fee), 0.0
            sells += 1
        nav.append(cash + shares * closing)
    return Crossover(pd.Series(nav, index=prices.index, name="nav"), buys, sells)


def metrics(nav: pd.Series) -> tuple[float, float, float]:
    """Cumulative return, calendar-time CAGR and close-to-close drawdown."""
    years = (nav.index[-1] - nav.index[0]).days / 365.25
    values = np.r_[1.0, nav.to_numpy()]
    return (
        float(values[-1] - 1),
        float(values[-1] ** (1 / years) - 1),
        float((values / np.maximum.accumulate(values) - 1).min()),
    )
