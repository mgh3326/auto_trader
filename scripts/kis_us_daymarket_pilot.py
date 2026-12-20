#!/usr/bin/env python3
"""Manual CLI for the KIS US day-market live pilot P6 (hk 7422).

Operator decision: decision/2026-11-30/at-p6-us-daymarket. ``run-once`` is a
dry run unless ``KIS_US_DAYMARKET_PILOT_ENABLED`` is exactly ``true`` and the
operator types ``--confirm`` for that run. ``readiness`` and ``status`` only
read. ``kill`` persists the kill switch in the shared journal.
"""

import argparse
import asyncio
import json
from datetime import datetime
from typing import Any

from app.services.kis_us_daymarket_pilot.journal import PilotJournal
from app.services.kis_us_daymarket_pilot.limits import SYMBOLS
from app.services.kis_us_daymarket_pilot.runner import (
    readiness,
    run_once,
    status_view,
)
from app.services.kis_us_daymarket_pilot.session import KST
from app.services.pilot_safety.alerts import alert, finish_alerts
from app.services.pilot_safety.level_plan_pick import LevelPlanRefused

_FAILURE_PREFIXES = (
    "unresolved",
    "position_carried",
    "account_binding",
    "recovery_required",
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("readiness", help="read account, USD cash, window, quotes")
    run = commands.add_parser("run-once", help="preview or run one foreground round")
    target = run.add_mutually_exclusive_group(required=True)
    target.add_argument("--symbol", choices=SYMBOLS)
    target.add_argument(
        "--level-plan-id",
        type=int,
        metavar="ID",
        help="select the entry symbol from this stored us_day level plan (active, "
        "buy, unexpired, in the locked set); it only tags the buy claim",
    )
    run.add_argument("--confirm", action="store_true")
    status = commands.add_parser("status", help="read the shared journal state")
    status.add_argument("--events", action="store_true", help="include all events")
    commands.add_parser("kill", help="persist the pilot kill switch")
    return parser.parse_args(argv)


async def execute(args: argparse.Namespace) -> dict[str, Any]:
    if args.command == "readiness":
        from app.services.kis_us_daymarket_pilot.broker import KisDaymarketBroker

        return await readiness(KisDaymarketBroker())
    journal = PilotJournal()
    if args.command == "run-once":
        plan = (
            {} if args.level_plan_id is None else {"level_plan_id": args.level_plan_id}
        )
        return await run_once(journal, symbol=args.symbol, confirm=args.confirm, **plan)
    now = datetime.now(KST)
    if args.command == "kill":
        await journal.kill(now)
        alert("kill", "P6 pilot killed", event_key="p6:kill")
        return {"status": "killed", "at": now.isoformat()}
    return status_view(await journal.snapshot(now), events=args.events)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        result = asyncio.run(finish_alerts(execute(args)))
    except Exception as exc:
        detail: dict[str, Any] = {"status": "blocked", "error_type": type(exc).__name__}
        if isinstance(exc, LevelPlanRefused):
            detail["reason"] = exc.reason
        print(json.dumps(detail))
        return 2
    print(json.dumps(result, default=str))
    if result.get("position_carried") is True:
        return 2
    return 2 if str(result.get("status", "")).startswith(_FAILURE_PREFIXES) else 0


if __name__ == "__main__":
    raise SystemExit(main())
