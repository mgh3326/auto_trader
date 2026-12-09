"""Report paired level-plan mock executions over a half-open UTC window."""

from __future__ import annotations

import argparse
import asyncio
import json
from collections import Counter, defaultdict
from datetime import UTC, datetime
from decimal import Decimal

from app.services.candidate_scoring.arm_rules import CURRENCY, leg_cost
from app.services.level_plan_mock_executor.constants import (
    ARMS,
    ARMS_NOT_APPLICABLE,
    ENTRY_STYLES,
    FULL_SCORE,
    MOCK_VENUES,
    PLAN_MARKET_KR,
    PLAN_MARKET_US,
    PRICE_ONLY,
    VENUE_BINANCE_SPOT_DEMO,
    VENUE_KIS_MOCK,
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
        for (_, _, label), legs in groups.items():
            entry = next((row for row in legs if row.meta["leg"] == "entry"), None)
            if (
                entry is None
                or label in ENTRY_STYLES  # the entry A/B books report separately
                or entry.meta.get("order_style", "passive") != style
            ):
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


def _in_window(value: str | None, start: datetime, end: datetime) -> bool:
    return value is not None and start <= datetime.fromisoformat(value) < end


def _entry_episode(entry, legs, *, start, end, rate) -> dict | None:
    """One style's plan version inside the window; ``None`` when nothing happened."""
    watches = (entry.meta.get("entry_ab") or {}).get("watches", {})
    sessions, signals, replay = [], [], 0
    for date, watch in sorted(watches.items()):
        live = [s for s in watch["signals"] if _in_window(s["signal_at"], start, end)]
        old = sum(_in_window(r["signal_at"], start, end) for r in watch["replay_only"])
        signals += live
        replay += old
        if _in_window(watch["close"], start, end):
            sessions.append(
                {
                    "date": date,
                    "outcome": "fired"
                    if watch["signals"]
                    else watch["not_fired"] or "pending",
                    "replay_only": len(watch["replay_only"]),
                    "refused": [
                        s["refused"] for s in watch["signals"] if "refused" in s
                    ],
                }
            )
    sent = (
        entry.status != "planned"
        and not entry.meta.get("no_order_proven")
        and _in_window(entry.meta.get("entry_claimed_at"), start, end)
    )
    held = entry.opened_at is not None and entry.opened_at < end
    trip = _round_trip(entry, legs, rate) if held else None
    closed = trip is not None and start <= trip[0] < end
    still_open = held and (trip is None or trip[0] >= end)
    if not (sessions or signals or replay or sent or closed or still_open):
        return None
    plan_price = entry.meta.get("plan", {}).get("price_lower")
    exits = [row for row in legs if row.exit_price is not None] if closed else []
    sold = sum(Decimal(row.meta["filled_qty"]) for row in exits)
    return {
        "symbol": entry.meta["plan"]["symbol"],
        "plan_version": entry.meta["plan_version"],
        "entry_style": entry.meta["arm"],
        "recovery_line": entry.meta.get("recovery_line"),
        "recovery_line_source": entry.meta.get("recovery_line_source"),
        "sessions": sessions,
        "replay_only": replay,
        "fired_at": signals[0]["signal_at"] if signals else None,
        "refused": [s["refused"] for s in signals if "refused" in s],
        "sent": sent,
        "filled": sent and held,
        "entry_price": str(entry.entry_price) if held else None,
        "fill_vs_plan_bps": str((entry.entry_price / Decimal(plan_price) - 1) * 10_000)
        if sent and held and plan_price is not None
        else None,
        "exit": "+".join(sorted({row.meta["leg"] for row in exits}))
        if closed
        else "open"
        if still_open
        else None,
        "exit_price": str(
            sum(Decimal(row.meta["filled_qty"]) * row.exit_price for row in exits)
            / sold
        )
        if closed
        else None,
        "net_pnl": str(trip[1]) if closed else None,
    }


def _entry_ab(groups, *, start, end, rate) -> dict:
    """Per entry style (hk 8466): fired, sent, filled, fill vs plan, exit, net."""
    episodes = []
    for (_, _, label), legs in groups.items():
        if label not in ENTRY_STYLES:
            continue
        entry = next((row for row in legs if row.meta["leg"] == "entry"), None)
        if entry is None:
            continue
        episode = _entry_episode(entry, legs, start=start, end=end, rate=rate)
        if episode is not None:
            episodes.append(episode)
    episodes.sort(key=lambda e: (e["symbol"], e["plan_version"], e["entry_style"]))
    styles = {}
    for style in ENTRY_STYLES:
        own = [e for e in episodes if e["entry_style"] == style]
        sent = sum(e["sent"] for e in own)
        filled = sum(e["filled"] for e in own)
        deviations = [
            Decimal(e["fill_vs_plan_bps"]) for e in own if e["fill_vs_plan_bps"]
        ]
        sessions = [s for e in own for s in e["sessions"]]
        trips = [e for e in own if e["net_pnl"] is not None]
        styles[style] = {
            "sessions": len(sessions),
            "not_fired": dict(
                Counter(
                    s["outcome"]
                    for s in sessions
                    if s["outcome"] not in ("fired", "pending")
                )
            ),
            "pending_sessions": sum(s["outcome"] == "pending" for s in sessions),
            "replay_only_signals": sum(e["replay_only"] for e in own),
            "fired": sum(e["fired_at"] is not None for e in own),
            "refused": dict(Counter(r for e in own for r in e["refused"])),
            "sent": sent,
            "filled": filled,
            "fill_rate": str(Decimal(filled) / sent) if sent else None,
            "mean_fill_vs_plan_bps": str(sum(deviations) / len(deviations))
            if deviations
            else None,
            "closed_round_trips": len(trips),
            "exits": dict(Counter(e["exit"] for e in trips)),
            "open_positions": sum(e["exit"] == "open" for e in own),
            "net_pnl": str(sum((Decimal(e["net_pnl"]) for e in trips), Decimal(0))),
        }
    return {
        "fill_vs_plan_basis": "plan buy limit (price_lower)",
        "styles": styles,
        "episodes": episodes,
    }


def summarize(rows, *, venue: str, start: datetime, end: datetime) -> dict:
    market = PLAN_MARKET_KR if venue == VENUE_KIS_MOCK else PLAN_MARKET_US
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
        "entry_ab": _entry_ab(groups, start=start, end=end, rate=rate),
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
