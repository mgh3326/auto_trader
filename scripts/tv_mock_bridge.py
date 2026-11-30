"""hk 7442 TradingView alert -> mock order bridge CLI (manual, no scheduler).

``plan`` resolves recorded alerts against the registry without writing or
contacting a broker. ``run`` requires ``TV_MOCK_BRIDGE_ENABLED="true"`` and a
per-call ``--confirm``, and produces at most one mock order per alert through
the existing mock venue gates and one-send journal claim.
"""

from __future__ import annotations

import argparse
import asyncio
import json

from sqlalchemy import select

from app.models.tradingview_alert import TradingViewAlert
from app.services.mock_strategy.recorder import MockStrategyRecorder
from app.services.tv_mock_bridge import (
    client_order_id,
    load_registry,
    plan_for_alert,
    reconcile_signal,
    require_bridge_enabled,
    run_signal,
)


async def _plan(args: argparse.Namespace) -> dict:
    require_bridge_enabled()
    registry = load_registry()
    from app.core.db import AsyncSessionLocal

    plans = []
    async with AsyncSessionLocal() as session:
        for signal_id in args.signal_id:
            alert = (
                await session.scalars(
                    select(TradingViewAlert).where(
                        TradingViewAlert.signal_id == signal_id
                    )
                )
            ).one_or_none()
            if alert is None:
                plans.append({"signal_id": signal_id, "status": "unknown_signal"})
                continue
            plan = plan_for_alert(alert, registry)
            if plan is None:
                plans.append({"signal_id": signal_id, "status": "unregistered"})
                continue
            plans.append(
                {
                    "signal_id": signal_id,
                    "status": "registered",
                    "venue": plan.route.venue,
                    "symbol": plan.symbol,
                    "side": plan.side,
                    "qty": str(plan.route.qty) if plan.route.qty else None,
                    "notional": str(plan.route.notional)
                    if plan.route.notional
                    else None,
                    "client_order_id": client_order_id(signal_id),
                }
            )
    return {"plans": plans}


async def _run(args: argparse.Namespace) -> dict:
    require_bridge_enabled()
    if args.confirm is not True:
        raise ValueError("confirm=True required")
    registry = load_registry()
    recorder = MockStrategyRecorder()
    outcomes = []
    for signal_id in args.signal_id:
        outcomes.append(
            await run_signal(
                signal_id,
                registry=registry,
                recorder=recorder,
                confirm=args.confirm,
            )
        )
    return {"orders": outcomes}


async def _status(args: argparse.Namespace) -> dict:
    require_bridge_enabled()
    recorder = MockStrategyRecorder()
    row = await recorder.get(client_order_id(args.signal_id))
    if row is None:
        return {"signal_id": args.signal_id, "status": "no_journal_row"}
    return {
        "signal_id": args.signal_id,
        "client_order_id": row.client_order_id,
        "venue": row.venue,
        "symbol": row.symbol,
        "side": row.side,
        "status": row.status,
        "broker_order_id": row.broker_order_id,
    }


async def _reconcile(args: argparse.Namespace) -> dict:
    require_bridge_enabled()
    return await reconcile_signal(args.signal_id, recorder=MockStrategyRecorder())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("plan", "run"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--signal-id", action="append", required=True)
        if name == "run":
            cmd.add_argument("--confirm", action="store_true")
    for name in ("status", "reconcile"):
        sub.add_parser(name).add_argument("--signal-id", required=True)

    args = parser.parse_args()
    handler = {"plan": _plan, "run": _run, "status": _status, "reconcile": _reconcile}[
        args.command
    ]
    try:
        result = asyncio.run(handler(args))
    except Exception as exc:
        parser.exit(1, f"{args.command} failed ({type(exc).__name__})\n")
    print(json.dumps(result, indent=2, default=str))


if __name__ == "__main__":
    main()
