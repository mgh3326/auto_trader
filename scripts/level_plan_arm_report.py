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
    MARKETABLE_ARMS,
    MOCK_VENUES,
    ORDER_STYLES,
    PLAN_MARKET_US,
    PRICE_ONLY,
    VENUE_BINANCE_SPOT_DEMO,
)
from app.services.level_plan_mock_executor.journal import is_executor_leg
from app.services.mock_strategy.recorder import MockStrategyRecorder


def round_trip(entry, legs, rate) -> tuple[datetime, Decimal] | None:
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


def entry_price_before(entry, end: datetime) -> Decimal | None:
    for observed_at, price in reversed(entry.meta.get("entry_fill_prices", ())):
        if datetime.fromisoformat(observed_at) < end:
            return Decimal(price)
    # Rows written before price snapshots may have only a cumulative average.
    observed_at = entry.meta.get("fill_observed_at")
    if observed_at and datetime.fromisoformat(observed_at) < end:
        return entry.entry_price
    return None


def summarize_styles(groups, *, start: datetime, end: datetime, rate: Decimal) -> dict:
    totals = {
        style: {
            "plans_eligible": 0,
            "entries_sent": 0,
            "broker_fills": 0,
            "closed_round_trips": 0,
            "net_pnl": Decimal(0),
        }
        for style in ORDER_STYLES
    }
    slippage: dict = {style: [] for style in ORDER_STYLES}
    plans: dict = defaultdict(dict)
    for (account, _, arm, style), legs in groups.items():
        entry = next((row for row in legs if row.meta["leg"] == "entry"), None)
        if entry is None or entry.meta.get("order_style") not in ORDER_STYLES:
            continue
        recorded_at = datetime.fromisoformat(entry.meta["recorded_at"])
        eligible = start <= recorded_at < end
        broker_observed_at = entry.meta.get("broker_observed_at")
        # The supported rollback image stamps first fill, but not first broker
        # observation. A proved fill gives an upper bound on when it was sent.
        sent_at = (
            datetime.fromisoformat(broker_observed_at)
            if broker_observed_at is not None
            else entry.opened_at
        )
        sent = bool(entry.broker_order_id) and sent_at is not None and sent_at < end
        filled = (
            sent
            and entry.opened_at is not None
            and entry.opened_at < end
            and Decimal(entry.meta.get("filled_qty", "0")) > 0
        )
        bps = None
        entry_price = entry_price_before(entry, end) if filled else None
        if entry_price is not None:
            plan_price = Decimal(entry.meta["plan"]["price_lower"])
            bps = (entry_price / plan_price - 1) * 10_000
        closed = round_trip(entry, legs, rate) if filled else None
        pnl = closed[1] if closed is not None and start <= closed[0] < end else None
        metrics = totals[style]
        if eligible:
            metrics["plans_eligible"] += 1
            metrics["entries_sent"] += sent
            metrics["broker_fills"] += filled
            if bps is not None:
                slippage[style].append(bps)
        if pnl is not None:
            metrics["closed_round_trips"] += 1
            metrics["net_pnl"] += pnl
        if eligible or pnl is not None:
            key = (account, entry.symbol, entry.meta["plan_version"], arm)
            plans[key][style] = (
                entry.meta["plan_id"],
                {
                    "entry_sent": sent,
                    "broker_fill": filled,
                    "entry_vs_plan_bps": bps,
                    "closed_round_trips": int(pnl is not None),
                    "net_pnl": pnl,
                },
            )
    for style, metrics in totals.items():
        sent = metrics["entries_sent"]
        metrics["fill_rate"] = (
            str(Decimal(metrics["broker_fills"]) / sent) if sent else None
        )
        values = slippage[style]
        metrics["entry_vs_plan_bps"] = (
            str(sum(values) / len(values)) if values else None
        )
        metrics["net_pnl"] = str(metrics["net_pnl"])

    paired = []
    for (account, symbol, version, arm), styles in sorted(plans.items()):
        if len(styles) == 2:
            passive_id, passive = styles["passive"]
            marketable_id, marketable = styles["marketable"]
            paired.append(
                {
                    "account_ref": account,
                    "symbol": symbol,
                    "plan_version": version,
                    "plan_ids": {"passive": passive_id, "marketable": marketable_id},
                    "arm": arm,
                    "marketable_minus_passive": differences(marketable, passive),
                }
            )
    return {"order_styles": totals, "marketable_minus_passive_by_plan": paired}


def differences(left: dict, right: dict) -> dict:
    return {
        key: (
            None
            if left[key] is None or right[key] is None
            else left[key] - right[key]
            if isinstance(left[key], int)
            else str(Decimal(left[key]) - Decimal(right[key]))
        )
        for key in left
    }


def summarize(rows, *, venue: str, start: datetime, end: datetime) -> dict:
    market = PLAN_MARKET_US
    rate = leg_cost(market)
    groups = defaultdict(list)
    for row in rows:
        if is_executor_leg(row):
            label = row.meta.get("arm")
            arm = MARKETABLE_ARMS.get(label, label)
            if arm in ARMS:
                style = "marketable" if label in MARKETABLE_ARMS else "passive"
                groups[row.account_ref, row.episode_id, arm, style].append(row)

    arms = {}
    for arm in ARMS:
        entries = open_positions = 0
        pnls = []
        for (_, _, label, style), legs in groups.items():
            if label != arm or style != "passive":
                continue
            entry = next((row for row in legs if row.meta["leg"] == "entry"), None)
            if entry is None or entry.opened_at is None or entry.opened_at >= end:
                continue
            if (
                entry.strategy_id
                not in {f"level_plan.v1.{arm}", f"level_plan.v1.{arm}.passive"}
                and entry.meta.get("comparison_adopted") is not True
            ):
                continue
            entries += start <= entry.opened_at
            closed = round_trip(entry, legs, rate)
            if closed is None or closed[0] >= end:
                open_positions += 1
            elif closed[0] >= start:
                pnls.append(closed[1])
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
        "full_score_minus_price_only": differences(full, price),
        **summarize_styles(groups, start=start, end=end, rate=rate),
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
