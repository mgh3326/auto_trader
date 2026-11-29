"""Daily capital metrics and paired inference for the fixed ORB replay."""

from __future__ import annotations

import math
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_CEILING, Decimal, localcontext

from .rules import COSTS_BP, SymbolRuleResult
from .sessions import CONFIRMATORY_START, xnys_sessions

WEIGHTS = {"QQQ": Decimal("0.5"), "NVDA": Decimal("0.5")}
BOOTSTRAP_BLOCKS = (5, 10, 20)
BOOTSTRAP_REPLICATES = 10_000
BOOTSTRAP_SEED = 7245


@dataclass(frozen=True)
class CapitalDay:
    session_date: date
    n1_bp: Decimal
    n2_bp: Decimal
    difference_bp: Decimal
    both_trade_delay_bp: Decimal
    n1_only_avoided_bp: Decimal
    n1_only_saved_cost_bp: Decimal
    no_trade_bp: Decimal


def _bootstrap_mean_bounds(
    values: Sequence[Decimal], *, block_size: int, seed: int, replicates: int
) -> tuple[Decimal, Decimal]:
    """Circular moving-block bootstrap percentile bounds for the daily mean."""
    if not values:
        raise ValueError("bootstrap requires at least one common session")
    if block_size < 1 or replicates < 1:
        raise ValueError("block_size and replicates must be positive")
    rng = random.Random(seed)
    count = len(values)
    block_count = math.ceil(count / block_size)
    estimates: list[Decimal] = []
    for _ in range(replicates):
        sampled: list[Decimal] = []
        for _ in range(block_count):
            start = rng.randrange(count)
            sampled.extend(
                values[(start + offset) % count] for offset in range(block_size)
            )
        estimates.append(sum(sampled[:count], Decimal(0)) / count)
    estimates.sort()
    # Nearest-rank empirical quantiles; the interval is one-sided at 97.5%.
    lower = estimates[max(0, math.ceil(0.025 * replicates) - 1)]
    upper = estimates[min(replicates - 1, math.ceil(0.975 * replicates) - 1)]
    return lower, upper


def _sample_stddev(values: Sequence[Decimal]) -> Decimal | None:
    if len(values) < 2:
        return None
    mean = sum(values, Decimal(0)) / len(values)
    variance = sum(((value - mean) ** 2 for value in values), Decimal(0)) / (
        len(values) - 1
    )
    return variance.sqrt()


def _required_sessions(
    stddev: Decimal, *, threshold: Decimal, detectable_mean: Decimal
) -> int:
    gap = detectable_mean - threshold
    if gap <= 0:
        raise ValueError("detectable_mean must exceed the decision threshold")
    z_alpha = Decimal("1.959963984540054")
    z_power = Decimal("0.8416212335729143")
    estimate = ((z_alpha + z_power) * stddev / gap) ** 2
    return max(1, int(estimate.to_integral_value(rounding=ROUND_CEILING)))


def daily_capital_metrics(
    *,
    sessions: Sequence[date],
    results: Mapping[str, Mapping[int, SymbolRuleResult]],
    symbols: Sequence[str] = ("QQQ", "NVDA"),
    seed: int = BOOTSTRAP_SEED,
    replicates: int = BOOTSTRAP_REPLICATES,
    derive_sample_size: bool = False,
) -> dict[str, object]:
    """Build common-complete daily 50:50 returns, paired deltas and inference."""
    if tuple(symbols) != tuple(WEIGHTS):
        raise ValueError("daily capital analysis is fixed to QQQ and NVDA at 50% each")
    ordered_sessions = sorted(sessions)
    if len(ordered_sessions) != len(set(ordered_sessions)):
        raise ValueError("sessions must be unique")
    incomplete_by_symbol: dict[str, dict[date, str]] = {}
    trades_by_symbol: dict[str, dict[int, dict[date, Decimal]]] = {}
    for symbol in symbols:
        if symbol not in results or any(n not in results[symbol] for n in (1, 2)):
            raise ValueError(f"results must include N=1 and N=2 for {symbol}")
        n_results = {n: results[symbol][n] for n in (1, 2)}
        incomplete = dict(n_results[1].incomplete)
        if incomplete != dict(n_results[2].incomplete):
            raise ValueError(
                f"incomplete sessions differ between N values for {symbol}"
            )
        incomplete_by_symbol[symbol] = incomplete
        n1_trades = {
            trade.session_date: trade.gross_bp for trade in n_results[1].trades
        }
        n2_trades = {
            trade.session_date: trade.gross_bp for trade in n_results[2].trades
        }
        if not set(n2_trades).issubset(n1_trades):
            raise ValueError(f"N=2 trades must be a subset of N=1 trades for {symbol}")
        trades_by_symbol[symbol] = {1: n1_trades, 2: n2_trades}

    common = [
        day
        for day in ordered_sessions
        if all(day not in incomplete_by_symbol[symbol] for symbol in symbols)
    ]
    days_by_cost: dict[int, list[CapitalDay]] = {}
    for cost in COSTS_BP:
        rows: list[CapitalDay] = []
        both_trade_count = n1_only_count = no_trade_count = 0
        for day in common:
            with localcontext() as context:
                context.prec = 60
                n1 = Decimal(0)
                n2 = Decimal(0)
                delay = Decimal(0)
                avoided = Decimal(0)
                saved_cost = Decimal(0)
                for symbol in symbols:
                    weight = WEIGHTS[symbol]
                    g1 = trades_by_symbol[symbol][1].get(day)
                    g2 = trades_by_symbol[symbol][2].get(day)
                    if g1 is not None:
                        n1 += weight * (g1 - cost)
                    if g2 is not None:
                        n2 += weight * (g2 - cost)
                    if g1 is not None and g2 is not None:
                        both_trade_count += 1
                        delay += weight * (g2 - g1)
                    elif g1 is not None:
                        n1_only_count += 1
                        avoided -= weight * g1
                        saved_cost += weight * cost
                    else:
                        no_trade_count += 1
                difference = n2 - n1
                decomposition = delay + avoided + saved_cost
                if difference != decomposition:
                    raise AssertionError(
                        "paired H2 decomposition does not sum to the daily difference"
                    )
                no_trade = Decimal(0)
            rows.append(
                CapitalDay(
                    day, n1, n2, difference, delay, avoided, saved_cost, no_trade
                )
            )
        days_by_cost[cost] = rows

    output_costs: list[dict[str, object]] = []
    for cost, rows in days_by_cost.items():
        h1_values = [row.n1_bp for row in rows]
        h2_values = [row.difference_bp for row in rows]
        n2_values = [row.n2_bp for row in rows]
        h1_stddev = _sample_stddev(h1_values)
        h2_stddev = _sample_stddev(h2_values)
        bootstrap: dict[str, object] = {}
        for hypothesis, values in (("H1", h1_values), ("H2", h2_values)):
            block_bounds = {}
            for block in BOOTSTRAP_BLOCKS:
                if values:
                    lower, upper = _bootstrap_mean_bounds(
                        values,
                        block_size=block,
                        seed=seed,
                        replicates=replicates,
                    )
                else:
                    lower = upper = None
                block_bounds[str(block)] = {
                    "lower_97_5_bp_per_day": lower,
                    "upper_97_5_bp_per_day": upper,
                }
            bootstrap[hypothesis] = {
                "mean_bp_per_day": sum(values, Decimal(0)) / len(values)
                if values
                else None,
                "blocks": block_bounds,
            }
        with localcontext() as context:
            context.prec = 60
            decomposition_totals = {
                "both_trade_entry_delay": sum(
                    (row.both_trade_delay_bp for row in rows), Decimal(0)
                ),
                "n1_only_avoided_pnl": sum(
                    (row.n1_only_avoided_bp for row in rows), Decimal(0)
                ),
                "n1_only_saved_cost": sum(
                    (row.n1_only_saved_cost_bp for row in rows), Decimal(0)
                ),
                "no_trade": sum((row.no_trade_bp for row in rows), Decimal(0)),
                "difference": sum((row.difference_bp for row in rows), Decimal(0)),
            }
        output_costs.append(
            {
                "cost_bp": cost,
                "H1_sample_stddev_bp_per_day": h1_stddev,
                "H2_sample_stddev_bp_per_day": h2_stddev,
                "n2_mean_bp_per_day": sum(n2_values, Decimal(0)) / len(n2_values)
                if n2_values
                else None,
                "decomposition_counts_symbol_days": {
                    "both_trade": both_trade_count,
                    "n1_only": n1_only_count,
                    "no_trade": no_trade_count,
                },
                "days": [
                    {
                        "session_date": row.session_date,
                        "n1_bp": row.n1_bp,
                        "n2_bp": row.n2_bp,
                        "difference_bp": row.difference_bp,
                        "decomposition_bp": {
                            "both_trade_entry_delay": row.both_trade_delay_bp,
                            "n1_only_avoided_pnl": row.n1_only_avoided_bp,
                            "n1_only_saved_cost": row.n1_only_saved_cost_bp,
                            "no_trade": row.no_trade_bp,
                        },
                    }
                    for row in rows
                ],
                "decomposition_totals_bp": decomposition_totals,
                "bootstrap": bootstrap,
            }
        )

    excluded = {
        symbol: [
            {
                "session_date": day,
                "reason": incomplete_by_symbol[symbol].get(
                    day, "other_symbol_incomplete"
                ),
            }
            for day in sorted(incomplete_by_symbol[symbol])
            if day in ordered_sessions and day not in common
        ]
        for symbol in symbols
    }
    for symbol in symbols:
        already_listed = {row["session_date"] for row in excluded[symbol]}
        excluded[symbol].extend(
            {"session_date": day, "reason": "other_symbol_incomplete"}
            for day in ordered_sessions
            if day not in common
            and day not in incomplete_by_symbol[symbol]
            and day not in already_listed
        )
        excluded[symbol].sort(key=lambda row: row["session_date"])
    by_cost = {item["cost_bp"]: item for item in output_costs}
    primary = by_cost[10]
    high_cost = by_cost[25]
    target = Decimal(2)

    def decision(bounds: Mapping[str, Decimal | None]) -> str:
        lower = bounds["lower_97_5_bp_per_day"]
        upper = bounds["upper_97_5_bp_per_day"]
        if lower is not None and lower > target:
            return "pass"
        if upper is not None and upper < target:
            return "below_target"
        return "inconclusive"

    h1_bounds = primary["bootstrap"]["H1"]["blocks"]["5"]
    h2_bounds = primary["bootstrap"]["H2"]["blocks"]["5"]
    n2_mean = primary["n2_mean_bp_per_day"]
    missing_fraction = (
        Decimal(len(ordered_sessions) - len(common)) / len(ordered_sessions)
        if ordered_sessions
        else None
    )
    sample_size_plan: dict[str, object] | None = None
    if (
        derive_sample_size
        and primary["H1_sample_stddev_bp_per_day"] is not None
        and primary["H2_sample_stddev_bp_per_day"] is not None
    ):
        threshold = Decimal(2)
        detectable_mean = Decimal(5)
        required = {
            "H1": _required_sessions(
                primary["H1_sample_stddev_bp_per_day"],
                threshold=threshold,
                detectable_mean=detectable_mean,
            ),
            "H2": _required_sessions(
                primary["H2_sample_stddev_bp_per_day"],
                threshold=threshold,
                detectable_mean=detectable_mean,
            ),
        }
        needed = max(required.values())
        future_sessions = xnys_sessions(CONFIRMATORY_START, date(2040, 12, 31))
        if needed > len(future_sessions):
            raise ValueError("sample-size estimate exceeds available planning calendar")
        sample_size_plan = {
            "source_cost_bp": 10,
            "threshold_bp_per_day": threshold,
            "detectable_mean_bp_per_day": detectable_mean,
            "effect_above_threshold_bp_per_day": detectable_mean - threshold,
            "power": Decimal("0.80"),
            "one_sided_alpha": Decimal("0.025"),
            "formula": "ceil(((z_0.975 + z_0.80) * sample_stddev / (detectable_mean - threshold)) ** 2); z values are 1.959963984540054 and 0.8416212335729143",
            "required_sessions_by_hypothesis": required,
            "chosen_sessions": needed,
            "confirmatory_start": CONFIRMATORY_START,
            "confirmatory_end": future_sessions[needed - 1],
        }
    return {
        "sample": {
            "scheduled_sessions": len(ordered_sessions),
            "common_complete_sessions": len(common),
            "excluded_common_sessions": len(ordered_sessions) - len(common),
            "missing_common_fraction": missing_fraction,
            "primary_dates": common,
            "excluded_by_symbol": excluded,
            "hold_if_missing_common_fraction_above": Decimal("0.05"),
        },
        "allocation": {symbol: WEIGHTS[symbol] for symbol in symbols},
        "bootstrap": {
            "method": "circular_moving_blocks; dates and symbol pairs kept together",
            "primary_block_sessions": 5,
            "sensitivity_block_sessions": [10, 20],
            "replicates": replicates,
            "seed": seed,
            "one_sided_confidence": Decimal("0.975"),
        },
        "decision": {
            "primary_cost_bp": 10,
            "target_bp_per_day": target,
            "hold_for_missing_common_sessions": missing_fraction is None
            or missing_fraction > Decimal("0.05"),
            "H1": decision(h1_bounds),
            "H2": decision(h2_bounds),
            "n2_absolute_mean_bp_per_day_at_10bp": n2_mean,
            "n2_adoptable_on_h2_alone": n2_mean is not None
            and n2_mean >= 0
            and decision(h2_bounds) == "pass",
            "cost_sensitive_sign_flip_at_25bp": {
                "H1": _opposite_sign(
                    primary["bootstrap"]["H1"]["mean_bp_per_day"],
                    high_cost["bootstrap"]["H1"]["mean_bp_per_day"],
                ),
                "N2_absolute": _opposite_sign(
                    primary["n2_mean_bp_per_day"], high_cost["n2_mean_bp_per_day"]
                ),
            },
        },
        "sample_size_plan": sample_size_plan,
        "costs": output_costs,
    }


def _opposite_sign(left: Decimal | None, right: Decimal | None) -> bool | None:
    if left is None or right is None:
        return None
    return (left > 0 > right) or (right > 0 > left)
