#!/usr/bin/env python3
"""Manual CLI for the KIS live P2 NXT pilot."""

import argparse
import asyncio
import json
from datetime import datetime
from typing import Any

from app.services.kis_live_p2_evidence import KST
from app.services.kis_live_p2_journal import PilotJournal
from app.services.kis_live_p2_resolve import (
    DEFAULT_ACTOR,
    DEFAULT_REASON,
    resolve_claim,
)
from app.services.kis_live_p2_runner import SYMBOLS, run_once
from app.services.pilot_safety.alerts import alert, finish_alerts


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run-once", help="preview or run one foreground cycle")
    run.add_argument("--session", choices=("nxt_pre", "nxt_after"), required=True)
    target = run.add_mutually_exclusive_group(required=True)
    target.add_argument("--symbol", choices=SYMBOLS)
    target.add_argument(
        "--level-plan-id",
        type=int,
        metavar="ID",
        help="select the entry symbol from this stored kr_nxt level plan (active, buy, "
        "unexpired, in the locked set); it only tags the buy claim",
    )
    run.add_argument("--confirm", action="store_true")
    run.add_argument(
        "--broker",
        choices=("kis", "toss"),
        default="kis",
        help="order route; toss also needs KIS_LIVE_P2_NXT_TOSS_ENABLED and nxt_pre",
    )
    status = commands.add_parser("status", help="read the shared journal state")
    status.add_argument(
        "--events", action="store_true", help="include measurement events"
    )
    commands.add_parser("kill", help="persist the pilot kill switch")
    resolve = commands.add_parser(
        "resolve",
        help="operator-attested terminalization of one allowlisted unresolved claim",
    )
    resolve.add_argument("--claim", required=True, help="allowlisted journal claim")
    resolve.add_argument(
        "--decision-ref",
        required=True,
        help="exact hk decision doc key recorded in the terminal event",
    )
    resolve.add_argument("--actor", default=DEFAULT_ACTOR)
    resolve.add_argument("--reason", default=DEFAULT_REASON)
    resolve.add_argument(
        "--commit",
        action="store_true",
        help="append the terminal event (also needs KIS_LIVE_P2_NXT_ENABLED=true)",
    )
    return parser.parse_args(argv)


async def execute(args: argparse.Namespace) -> dict[str, Any]:
    journal = PilotJournal()
    if args.command == "run-once":
        plan = (
            {} if args.level_plan_id is None else {"level_plan_id": args.level_plan_id}
        )
        if args.broker == "toss":
            return await run_once(
                journal,
                session=args.session,
                symbol=args.symbol,
                confirm=args.confirm,
                broker_name="toss",
                **plan,
            )
        return await run_once(
            journal,
            session=args.session,
            symbol=args.symbol,
            confirm=args.confirm,
            **plan,
        )
    now = datetime.now(KST)
    if args.command == "resolve":
        return await resolve_claim(
            journal,
            claim=args.claim,
            decision_ref=args.decision_ref,
            actor=args.actor,
            reason=args.reason,
            commit=args.commit,
            now=now,
        )
    if args.command == "kill":
        await journal.kill(now)
        alert("kill", "P2 pilot killed", event_key="p2:kill")
        return {"status": "killed", "at": now.isoformat()}
    state = await journal.snapshot(now)
    response = {
        "killed": state.killed,
        "pending": state.pending,
        "unresolved": state.unresolved,
        "orders_today": state.orders_today,
        "daily_loss_limit_reached": state.daily_loss_limit_reached,
        "krx_after_market": "unsupported_by_documented_api",
    }
    if args.events:
        response["events"] = [
            {
                "signal_id": item.signal_id,
                "kind": item.kind,
                "at": item.at.isoformat(),
                "payload": item.payload,
            }
            for item in state.events
        ]
    return response


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        result = asyncio.run(finish_alerts(execute(args)))
    except Exception as exc:
        detail = {"status": "blocked", "error_type": type(exc).__name__}
        reason = getattr(exc, "reason", None)
        if isinstance(reason, str):
            detail["reason"] = reason
        print(json.dumps(detail))
        return 2
    print(json.dumps(result))
    return 2 if str(result.get("status", "")).startswith("unresolved") else 0


if __name__ == "__main__":
    raise SystemExit(main())
