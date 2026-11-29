"""Window evaluation for hk 7339: rules, benchmarks, costs and signal-day variant.

Each window slices prices to its end before any computation, so the
exploration result never reads 2021 onward. The windows:

- exploration: common start (latest first valid rebalance among the four rules)
  through 2020-12-31. Sanity only, no parameter is chosen from it.
- test: 2021-01-01 (first session on or after) through 2024-12-31. Opened only
  after the manifest is registered and a look is counted.
"""

from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from research.us_etf_taa.engine import (
    build_calendar,
    rule_rebalances,
    simulate,
    summarize,
)
from research.us_etf_taa.rules import BENCHMARKS, RULE_TICKERS, RULES

COST_BPS = (30.0, 10.0)
PRIMARY_COST_BP = 30.0


@dataclass(frozen=True)
class Window:
    name: str
    start: str | None  # None: common start of the four rules
    end: str


WINDOWS = {
    "exploration": Window("exploration", None, "2020-12-31"),
    "test": Window("test", "2021-01-01", "2024-12-31"),
}


def evaluate(full: pd.DataFrame, window_name: str) -> dict[str, object]:
    window = WINDOWS[window_name]
    prices = full.loc[: pd.Timestamp(window.end)].dropna(subset=["SPY"])
    calendar = build_calendar(prices.index)

    shift0: dict[str, dict[int, dict[str, float]]] = {}
    audit: dict[str, list[dict[str, object]]] = {}
    for name, rule in RULES.items():
        shift0[name], audit[name] = rule_rebalances(
            prices, calendar, RULE_TICKERS[name], rule, shift=0
        )
    for name, rule in BENCHMARKS.items():
        key = "benchmark-spy" if name == "spy" else "benchmark-60-40"
        shift0[name], audit[name] = rule_rebalances(
            prices, calendar, RULE_TICKERS[key], rule, shift=0
        )

    if window.start is None:
        start_pos = max(min(shift0[name]) for name in RULES)
    else:
        start_pos = int(prices.index.searchsorted(pd.Timestamp(window.start)))
    end_pos = len(prices.index) - 1
    if start_pos >= end_pos:
        raise ValueError("window has no holding period")

    shift2: dict[str, dict[int, dict[str, float]]] = {}
    for name, rule in RULES.items():
        shift2[name], _ = rule_rebalances(
            prices, calendar, RULE_TICKERS[name], rule, shift=2
        )

    strategies: dict[str, dict[str, object]] = {}
    variants: dict[str, dict[str, object]] = {}
    for name in [*RULES, *BENCHMARKS]:
        key = (
            name
            if name in RULES
            else ("benchmark-spy" if name == "spy" else "benchmark-60-40")
        )
        tickers = list(RULE_TICKERS[key])
        strategies[name] = {}
        for cost in COST_BPS:
            run = simulate(
                prices[tickers], calendar, shift0[name], start_pos, end_pos, cost
            )
            strategies[name][f"{cost:g}bp"] = summarize(run)
        if name in RULES:
            variants[name] = {}
            for cost in COST_BPS:
                run = simulate(
                    prices[tickers], calendar, shift2[name], start_pos, end_pos, cost
                )
                variants[name][f"{cost:g}bp"] = summarize(run)

    def excess(name: str, benchmark: str) -> float:
        return float(
            strategies[name][f"{PRIMARY_COST_BP:g}bp"]["cagr"]  # type: ignore[index]
            - strategies[benchmark][f"{PRIMARY_COST_BP:g}bp"]["cagr"]  # type: ignore[index]
        )

    excess_spy = {name: excess(name, "spy") for name in RULES}
    excess_6040 = {name: excess(name, "60-40-spy-ief") for name in RULES}
    return {
        "window": window.name,
        "requested_start": window.start,
        "requested_end": window.end,
        "start": str(prices.index[start_pos].date()),
        "end": str(prices.index[end_pos].date()),
        "primary_cost_bp": PRIMARY_COST_BP,
        "strategies": strategies,
        "signal_day_variant_2_sessions_early": variants,
        "excess_cagr_vs_spy_30bp": excess_spy,
        "excess_cagr_vs_60_40_30bp": excess_6040,
        "rebalance_audit": audit,
        "pass_rule": {name: bool(excess_spy[name] > 0.0) for name in RULES},
    }
