"""Report paired level-plan mock executions over a half-open UTC window."""

from __future__ import annotations

import argparse
import asyncio
import json
from collections import defaultdict
from datetime import UTC, datetime
from decimal import Decimal

from app.services.candidate_scoring.arm_rules import CURRENCY, leg_cost
from app.services.level_plan_mock_executor.constants import (
    ARMS,
    ARMS_NOT_APPLICABLE,
    FULL_SCORE,
    MOCK_VENUES,
    PLAN_MARKET_US,
    PRICE_ONLY,
    VENUE_BINANCE_SPOT_DEMO,
)
from app.services.level_plan_mock_executor.core import ORDER_STYLE_RULE
from app.services.level_plan_mock_executor.journal import is_executor_leg
from app.services.mock_strategy.recorder import MockStrategyRecorder


def _round_trip(entry, legs, rate):
    exits = [row for row in legs if row.exit_price is not None]
    sold = sum(Decimal(row.meta["filled_qty"]) for row in exits)
    received = Decimal(entry.meta["net_qty"])
    if (
        sold < received
        or not exits
        or any(not row.meta.get("fill_observed_at") for row in exits)
    ):
        return None
    closed_at = max(
        datetime.fromisoformat(row.meta["fill_observed_at"]) for row in exits
    )
    entry_cash = Decimal(entry.meta["filled_qty"]) * entry.entry_price
    proceeds = sum(Decimal(row.meta["filled_qty"]) * row.exit_price for row in exits)
    return closed_at, proceeds * (1 - rate) - entry_cash * (1 + rate)


def _styles(groups, *, start, end, rate):
    styles = {}
    for style in ("passive", "marketable"):
        sent = filled = len_closed = 0
        deviations = []
        net_pnl = Decimal(0)
        for legs in groups.values():
            entry = next((row for row in legs if row.meta["leg"] == "entry"), None)
            if entry is None or entry.meta.get("order_style", "passive") != style:
                continue
            # Older entries have only the intent timestamp. Claim time is the
            # dispatch proxy for newer entries, including an ambiguous POST.
            stamp = entry.meta.get("entry_claimed_at") or entry.meta.get("recorded_at")
            in_cohort = (
                stamp
                and start <= datetime.fromisoformat(stamp) < end
                and entry.status != "planned"
                and not entry.meta.get("no_order_proven")
            )
            sent += bool(in_cohort)
            if entry.opened_at is None or entry.opened_at >= end:
                continue
            if in_cohort:
                filled += 1
                plan_price = entry.meta.get("plan", {}).get("price_lower")
                if plan_price is not None:
                    deviations.append(
                        (entry.entry_price / Decimal(plan_price) - 1) * 10_000
                    )
            trip = _round_trip(entry, legs, rate)
            if trip is not None and start <= trip[0] < end:
                len_closed += 1
                net_pnl += trip[1]
        styles[style] = {
            "plans_with_entry_sent": sent,
            "broker_filled_entries": filled,
            "fill_rate": str(Decimal(filled) / sent) if sent else None,
            "mean_entry_vs_plan_bps": str(sum(deviations) / len(deviations))
            if deviations
            else None,
            "closed_round_trips": len_closed,
            "net_pnl": str(net_pnl),
        }
    return styles


def summarize(rows, *, venue: str, start: datetime, end: datetime) -> dict:
    market = PLAN_MARKET_US
    rate = leg_cost(market)
    groups = defaultdict(list)
    for row in rows:
        arm = row.meta.get("arm")
        if is_executor_leg(row):
            groups[row.account_ref, row.episode_id, arm].append(row)

    arms = {}
    for arm in ARMS:
        entries = open_positions = 0
        pnls = []
        for (_, _, label), legs in groups.items():
            if label != arm:
                continue
            entry = next((row for row in legs if row.meta["leg"] == "entry"), None)
            if entry is None or entry.opened_at is None or entry.opened_at >= end:
                continue
            if (
                entry.strategy_id != f"level_plan.v1.{arm}"
                and entry.meta.get("comparison_adopted") is not True
            ):
                continue
            entries += start <= entry.opened_at
            trip = _round_trip(entry, legs, rate)
            if trip is None or trip[0] >= end:
                open_positions += 1
            elif trip[0] >= start:
                pnls.append(trip[1])
        arms[arm] = {
            "entries": entries,
            "closed_round_trips": len(pnls),
            "net_pnl": str(sum(pnls, Decimal(0))),
            "hit_rate": str(Decimal(sum(pnl > 0 for pnl in pnls)) / len(pnls))
            if pnls
            else None,
            "open_positions": open_positions,
        }
    full, price = arms[FULL_SCORE], arms[PRICE_ONLY]
    return {
        "venue": venue,
        "from": start.isoformat(),
        "to": end.isoformat(),
        "currency": CURRENCY[market],
        "cost_model": "stored_fill_prices_with_modeled_leg_cost",
        "modeled_fee_bps_per_leg": str(rate * 10_000),
        "arms": arms,
        "order_style_assignment": ORDER_STYLE_RULE,
        "order_style_cohort": (
            "One journal episode per account and ranking arm. Entries use the claim "
            "timestamp (legacy: intent timestamp), including ambiguous sends and "
            "excluding proven no-order rows. Fills are observed before the window "
            "ends. Round trips use the final exit observation in the window."
        ),
        "order_styles": _styles(groups, start=start, end=end, rate=rate),
        "full_score_minus_price_only": {
            key: (
                None
                if full[key] is None or price[key] is None
                else full[key] - price[key]
                if isinstance(full[key], int)
                else str(Decimal(full[key]) - Decimal(price[key]))
            )
            for key in full
        },
    }


async def run(*, venue: str, start: datetime, end: datetime) -> dict:
    if venue == VENUE_BINANCE_SPOT_DEMO:
        return {
            "venue": venue,
            "from": start.isoformat(),
            "to": end.isoformat(),
            "arm_status": ARMS_NOT_APPLICABLE,
        }
    rows = await MockStrategyRecorder().list_orders(venue=venue)
    return summarize(rows, venue=venue, start=start, end=end)


def utc_time(value: str) -> datetime:
    """A date starts at UTC midnight; a timestamp must include an offset."""
    instant = datetime.fromisoformat(value)
    if len(value) == 10:
        return instant.replace(tzinfo=UTC)
    if instant.utcoffset() is None:
        raise argparse.ArgumentTypeError("timestamp requires a UTC offset")
    return instant.astimezone(UTC)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--venue", choices=MOCK_VENUES, required=True)
    parser.add_argument("--from", dest="start", type=utc_time, required=True)
    parser.add_argument("--to", dest="end", type=utc_time, required=True)
    args = parser.parse_args(argv)
    if args.start >= args.end:
        parser.error("--from must precede --to")
    print(json.dumps(asyncio.run(run(**vars(args))), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
