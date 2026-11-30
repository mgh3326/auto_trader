"""Pure report math for live versus demo pairs (hk 7516). No I/O.

Unknown stays unknown: every metric is ``None`` when its evidence is missing,
and aggregates count only pairs where both sides are known. Nothing is ever
filled with zero.
"""

from __future__ import annotations

import statistics
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal

from app.services.brokers.binance.usdm_demo_live_pair.p4_journal import P4Action

BPS = Decimal(10_000)


def slippage_bp(
    side: str, reference: Decimal | None, avg: Decimal | None
) -> Decimal | None:
    """Cost-positive slippage against the decision quote, in basis points.

    A BUY that fills above its quote, or a SELL that fills below it, is a cost
    (positive). Returns ``None`` when the quote or the fill price is unknown.
    """
    if reference is None or avg is None or reference <= 0 or avg <= 0:
        return None
    if side == "BUY":
        return (avg - reference) / reference * BPS
    if side == "SELL":
        return (reference - avg) / reference * BPS
    return None


@dataclass(frozen=True)
class LegView:
    """One side (live or demo) of a pair, every field ``None`` when unknown."""

    status: str
    qty: Decimal | None
    avg_price: Decimal | None
    slippage_bp: Decimal | None
    fee: Decimal | None
    realized_pnl: Decimal | None


def leg_view(
    *,
    side: str,
    status: str,
    reference: Decimal | None,
    qty: Decimal | None,
    avg_price: Decimal | None,
    fee: Decimal | None,
    realized_pnl: Decimal | None,
) -> LegView:
    return LegView(
        status=status,
        qty=qty,
        avg_price=avg_price,
        slippage_bp=slippage_bp(side, reference, avg_price),
        fee=fee,
        realized_pnl=realized_pnl,
    )


def _diff(demo: Decimal | None, live: Decimal | None) -> Decimal | None:
    if demo is None or live is None:
        return None
    return demo - live


def pair_diff(live: LegView, demo: LegView) -> dict[str, Decimal | None]:
    """Demo minus live for slippage (bp), fee and realized PnL."""
    return {
        "slippage_diff_bp": _diff(demo.slippage_bp, live.slippage_bp),
        "fee_diff": _diff(demo.fee, live.fee),
        "pnl_diff": _diff(demo.realized_pnl, live.realized_pnl),
    }


def aggregate(
    diffs: Iterable[dict[str, Decimal | None]],
) -> dict[str, dict[str, str | int | None]]:
    """Mean and median per metric over pairs where that metric is known on both sides."""
    rows = list(diffs)
    report: dict[str, dict[str, str | int | None]] = {}
    for metric in ("slippage_diff_bp", "fee_diff", "pnl_diff"):
        values: list[Decimal] = [
            row[metric] for row in rows if row.get(metric) is not None
        ]
        if values:
            mean = sum(values, Decimal(0)) / len(values)
            median = statistics.median(values)
            report[metric] = {
                "n": len(values),
                "mean": str(mean),
                "median": str(median),
            }
        else:
            report[metric] = {"n": 0, "mean": None, "median": None}
    return report


def group_live_positions(actions: Sequence[P4Action]) -> list[list[P4Action]]:
    """Group live actions into holding windows: an entry plus the exits after it.

    A new non-exit action on the same symbol starts the next window. Used only to
    bound funding income to the window that the live exposure was held in.
    """
    groups: list[list[P4Action]] = []
    open_by_symbol: dict[str, list[P4Action]] = {}
    for action in sorted(actions, key=lambda item: (item.claim_time, item.claim_key)):
        if not action.is_exit or action.symbol not in open_by_symbol:
            group = [action]
            groups.append(group)
            open_by_symbol[action.symbol] = group
        else:
            open_by_symbol[action.symbol].append(action)
    return groups
