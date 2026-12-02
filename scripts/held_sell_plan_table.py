#!/usr/bin/env python3
"""Report stored held-position sell plans with no broker calls.

Run with `python -m scripts.held_sell_plan_table --format markdown`.
KR and NXT are alternative views of the same KR holdings. The two price
legs of a plan are alternatives for the same quantity.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_FLOOR, Decimal
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app.services.level_plans import held, readers, service, trigger_rules
from app.services.level_plans.vocabulary import (
    CRYPTO_QTY_STEP,
    UPBIT_KRW_MIN_ORDER_KRW,
)

if TYPE_CHECKING:
    from app.services.candidate_scoring.inputs import HeldAccount

MARKETS = ("kr", "kr_nxt", "us", "upbit")
BASIS_CODES = {
    held.BASIS_SWING: "resistance",
    held.BASIS_PRIOR_HIGH: "resistance",
    "resistance": "resistance",
    "valuation": "valuation",
    "thesis_change": "thesis_change",
}
MISSING_INPUTS = {
    "insufficient_history": "completed_daily_bars",
    "stale_bars": "fresh_daily_bars",
    "price_missing": "usable_price_levels",
    "calendar_unknown": "market_calendar",
    "held_quantity_unknown": "holding_quantity",
}
REVIEW_ZONES = {"kr": "Asia/Seoul", "kr_nxt": "Asia/Seoul", "us": "America/New_York"}


def _amount(value: Decimal) -> str:
    return format(value, "f")


def _classify(plan: dict, now: datetime) -> tuple[str, str | None, str | None]:
    if plan.get("side") != "reduce":
        return "defer", "held_level_plan_missing", "held_level_plan"
    held_input = plan.get("held") or {}
    target = held_input.get("take_profit") or {}
    reason = held_input.get("reason") or plan["reason_code"]
    if reason in MISSING_INPUTS:
        return "defer", reason, MISSING_INPUTS[reason]
    if target.get("price_basis") in {
        "average_cost",
        "break_even",
        "back_to_average_cost",
    }:
        return "defer", "average_cost_only", None
    if target.get("weak_basis") or reason in {
        "held_weak_price_basis",
        "held_net_return_below_minimum",
    }:
        return "defer", reason or "held_weak_price_basis", None
    if plan["state"] != "active":
        if reason in {"thesis_intact", "held_fully_reserved", "long_horizon_hold"}:
            return "hold", reason, None
        return "defer", reason or "held_plan_inactive", None
    if target.get("price_basis") not in BASIS_CODES:
        return "defer", "unsupported_take_profit_basis", None
    if not plan["last_bar_at"]:
        return "defer", "price_as_of_missing", "completed_daily_bars"
    if not plan["expiry"] or datetime.fromisoformat(plan["expiry"]) <= now:
        return "defer", "held_plan_expired", "unexpired_held_level_plan"
    trigger = plan.get("trigger") or {}
    price = plan.get("order_price") or {}
    if (
        trigger.get("kind") != trigger_rules.REDUCE_TRIGGER_KIND
        or price.get("method") != trigger_rules.REDUCE_PRICE_METHOD
        or not (trigger.get("params") or {}).get("min_bid_depth")
        or not all(
            (
                plan["quantity"],
                plan["sell_target_price"],
                plan["stop_price"],
                price.get("lower_bound"),
                price.get("upper_bound"),
            )
        )
    ):
        return "defer", "price_rule_missing", "held_price_rule"
    return "partial_reduce", None, None


def _legs(row: dict, plan: dict, quantity: Decimal) -> list[dict]:
    held_input = plan["held"]
    target = held_input["take_profit"]
    stop_basis = held_input.get("stop") or {}
    target_price = plan["sell_target_price"]
    stop = plan["stop_price"]
    common = {
        **{key: row[key] for key in ("market", "account", "symbol", "decision")},
        "quantity": _amount(quantity),
        "quote_currency": plan["quote_currency"],
        "price_as_of": plan["last_bar_at"],
        "expiry": plan["expiry"],
        "price_method": plan["order_price"]["method"],
        "trigger_context": {
            key: value
            for key, value in plan["trigger"]["params"].items()
            if key not in {"target_price", "stop_price", "min_bid_depth"}
        },
    }
    return [
        {
            **common,
            "leg": "take_profit",
            "target_limit": target_price,
            "price_basis": BASIS_CODES[target["price_basis"]],
            "price_basis_detail": target["price_basis"],
            "trigger": {
                "kind": "bid_at_or_above_target",
                "price": target_price,
                "min_bid_depth": plan["trigger"]["params"]["min_bid_depth"],
            },
        },
        {
            **common,
            "leg": "stop",
            "target_limit": plan["order_price"]["lower_bound"],
            "price_basis": "risk_reduction",
            "price_basis_detail": stop_basis.get("price_basis"),
            "trigger": {"kind": "bid_at_or_below_stop", "price": stop},
        },
    ]


def project_market(
    market: str,
    accounts: list[HeldAccount],
    batch: dict | None,
    recent: readers.SellReservations,
    older: readers.SellReservations,
    now: datetime,
) -> dict[str, Any]:
    """Join current holdings to stored plans, then cap each alternative leg."""
    plans = {p["symbol"]: p for p in batch["plans"]} if batch else {}
    accounts_by_symbol: dict[str, list[HeldAccount]] = defaultdict(list)
    for account in sorted(accounts, key=lambda item: item.ref):
        for symbol in account.quantities:
            accounts_by_symbol[symbol].append(account)
    day = now.astimezone(ZoneInfo(REVIEW_ZONES.get(market, "UTC"))).date()
    positions: list[dict] = []
    legs: list[dict] = []
    deferred: list[dict] = []
    issues: list[dict] = []
    for symbol, holders in sorted(accounts_by_symbol.items()):
        count = len(holders)
        recent_amount = recent.by_symbol.get(symbol, Decimal(0))
        older_amount = older.by_symbol.get(symbol, Decimal(0))
        reservation_reason = recent.reason or older.reason
        if not recent.known or not older.known:
            reservation_reason = reservation_reason or "sell_reservation_unknown"
            reserved = None
        else:
            reserved = recent_amount + older_amount
        if symbol in older.by_symbol:
            reservation_reason = "stale_open_sell_orders"
        elif count > 1 and reserved:
            reservation_reason = "sell_reservation_account_unverified"
        if reservation_reason:
            issues.append(
                {
                    "symbol": symbol,
                    "reason": reservation_reason,
                    "unallocated_reserved_sell_quantity": (
                        _amount(reserved)
                        if reserved is not None and count > 1
                        else None
                    ),
                }
            )

        plan = plans.get(symbol, {})
        held_input = plan.get("held") or {}
        thesis = held_input.get("thesis") or plan.get("long_horizon") or {}
        planned = held_input.get("quantity") or {}
        planned_accounts = {
            item["account_ref"]: Decimal(item["quantity"])
            for item in planned.get("accounts", [])
        }
        review = max(
            date.fromisoformat(thesis["next_review_date"])
            if thesis.get("next_review_date")
            else day + timedelta(days=1),
            day,
        ).isoformat()
        decision_from_plan, plan_reason, missing_from_plan = _classify(plan, now)
        remaining = Decimal(0)
        if decision_from_plan == "partial_reduce":
            remaining = Decimal(plan["quantity"])
            if not reservation_reason and planned.get("reservation_state") != "known":
                reservation_reason = "plan_sell_reservation_unknown"
                issues.append(
                    {
                        "symbol": symbol,
                        "reason": reservation_reason,
                        "unallocated_reserved_sell_quantity": None,
                    }
                )

        for account in holders:
            held_qty = account.quantities[symbol]
            decision, reason, missing = (
                decision_from_plan,
                plan_reason,
                missing_from_plan,
            )
            if not account.complete:
                decision, reason, missing = (
                    "defer",
                    "incomplete_holdings",
                    "complete_holdings_snapshot",
                )
            elif reservation_reason:
                decision, reason = "hold", reservation_reason
            elif decision == "partial_reduce" and account.ref not in planned_accounts:
                decision, reason, missing = (
                    "defer",
                    "held_plan_account_mismatch",
                    "account_bound_held_level_plan",
                )

            row = {
                "market": market,
                "account": account.ref,
                "symbol": symbol,
                "decision": decision,
                "reason": reason,
                "next_review_date": review,
                "thesis_state": thesis.get("state") or thesis.get("thesis_state"),
                "judgement": thesis.get("judgement"),
                "plan_version": plan.get("plan_version"),
                "mock_only": plan.get("mock_only"),
                "holdings_as_of": account.observed_at.isoformat(),
                "held_quantity": _amount(held_qty),
                "broker_sellable_quantity": None,
                "reserved_sell_quantity": (
                    _amount(reserved)
                    if reserved is not None and (count == 1 or reserved == 0)
                    else None
                ),
            }
            if decision == "partial_reduce":
                assert reserved is not None
                # Stored plan quantity was already reservation-adjusted. Cap it
                # with today's independent holdings-minus-reservations bound.
                quantity = min(
                    remaining, planned_accounts[account.ref], held_qty - reserved
                )
                step = CRYPTO_QTY_STEP if market == "upbit" else Decimal(1)
                quantity = quantity.quantize(step, rounding=ROUND_FLOOR)
                if quantity <= 0:
                    row.update(decision="hold", reason="no_unreserved_plan_quantity")
                elif (
                    market == "upbit"
                    and quantity * Decimal(plan["sell_target_price"])
                    < UPBIT_KRW_MIN_ORDER_KRW
                ):
                    row.update(decision="hold", reason="budget_below_min_notional")
                else:
                    if thesis.get("judgement") == "exit" and quantity == held_qty:
                        row["decision"] = "exit"
                    remaining -= quantity
                    legs.extend(_legs(row, plan, quantity))
            positions.append(row)
            if missing:
                deferred.append(
                    {
                        "account": account.ref,
                        "symbol": symbol,
                        "missing_input": missing,
                        "next_review_date": review,
                    }
                )

    return {
        "market": market,
        "holdings_market": "kr" if market == "kr_nxt" else market,
        "batch_id": batch["batch_id"] if batch else None,
        "incomplete_holdings_accounts": [
            item.ref for item in accounts if not item.complete
        ],
        "holdings_status": "unavailable"
        if not accounts
        else ("complete" if all(item.complete for item in accounts) else "incomplete"),
        "positions": positions,
        "sell_legs": legs,
        "deferred_missing_data": deferred,
        "reservation_issues": issues,
    }


async def read_report(session_factory, now: datetime, markets: tuple[str, ...]) -> dict:
    async with session_factory() as db, db.begin():
        await db.execute(
            text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        )
        await db.execute(text("SET LOCAL statement_timeout = '8s'"))
        evidence = {}
        tables = []
        for market in markets:
            holdings_market = "kr" if market == "kr_nxt" else market
            if holdings_market not in evidence:
                evidence[holdings_market] = (
                    await readers.held_accounts(db, holdings_market, now),
                    await readers.sell_reservations(db, holdings_market, now),
                    await readers.sell_reservations(
                        db, holdings_market, now, older_open_orders=True
                    ),
                )
            accounts, recent, older = evidence[holdings_market]
            batch = await service.read_current_v2(db, market)
            tables.append(project_market(market, accounts, batch, recent, older, now))
    return {
        "as_of": now.isoformat(),
        "quantity_basis": "stored_plan_capped_by_stored_holdings_and_market_ledger",
        "reservation_scope": "market_ledger",
        "broker_sellable_quantity_state": "not_stored_in_holdings_snapshot",
        "markets": tables,
    }


def _markdown(report: dict) -> str:
    lines = [
        "# Held sell plans",
        f"Snapshot as of {report['as_of']}.",
        "Quantities are estimates from stored plans, holdings and market ledgers. "
        "Stored holdings lack broker-confirmed sellable quantities.",
        "KR and NXT share holdings. Take-profit and stop rows are alternatives. "
        "The stop limit shown is the floor for the stored bid-based price rule.",
    ]
    sections = {
        "Positions": "positions",
        "Sell legs": "sell_legs",
        "Deferred for missing data": "deferred_missing_data",
        "Reservation issues": "reservation_issues",
    }
    for table in report["markets"]:
        lines.extend(
            (
                "",
                f"## {table['market']}",
                f"Holdings status **{table['holdings_status']}**.",
            )
        )
        if table["incomplete_holdings_accounts"]:
            accounts = ", ".join(table["incomplete_holdings_accounts"])
            lines.append(f"Incomplete accounts **{accounts}**.")
        for title, key in sections.items():
            lines.extend(("", f"### {title}", ""))
            rows = table[key]
            if not rows:
                lines.append("None.")
                continue
            columns = tuple(rows[0])
            lines.append("| " + " | ".join(columns) + " |")
            lines.append("| " + " | ".join("---" for _ in columns) + " |")
            for row in rows:
                cells = [
                    json.dumps(row[key], sort_keys=True)
                    if isinstance(row[key], dict)
                    else "—"
                    if row[key] is None
                    else str(row[key])
                    for key in columns
                ]
                lines.append(
                    "| " + " | ".join(cell.replace("|", r"\|") for cell in cells) + " |"
                )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--format", choices=("json", "markdown"), default="json")
    parser.add_argument("--market", action="append", choices=MARKETS)
    args = parser.parse_args(argv)
    try:
        from app.core.db import AsyncSessionLocal

        markets = tuple(dict.fromkeys(args.market)) if args.market else MARKETS
        report = asyncio.run(read_report(AsyncSessionLocal, datetime.now(UTC), markets))
    except Exception as exc:
        print(f"Held sell plan read failed ({type(exc).__name__})", file=sys.stderr)
        return 1
    print(
        _markdown(report) if args.format == "markdown" else json.dumps(report, indent=2)
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
