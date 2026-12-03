#!/usr/bin/env python3
"""Operator CLI for the shared pilot global-loss kill ledger (hk 7441).

``status`` prints the recorded kill state.
``kill --confirm`` forces the global kill; ``resume --confirm`` appends the
only event that lifts it — there is no other resume path.
"""

import argparse
import asyncio
import json
from typing import Any

from app.services.pilot_safety.alerts import alert, finish_alerts
from app.services.pilot_safety.kill_store import (
    _append_operator_resume,
    global_kill_state,
    persist_kill,
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="print kill state (no confirm needed)")
    kill = commands.add_parser("kill", help="force the global kill")
    kill.add_argument("--confirm", action="store_true")
    resume_cmd = commands.add_parser(
        "resume", help="operator resume — the only way to lift the kill"
    )
    resume_cmd.add_argument("--confirm", action="store_true")
    resume_cmd.add_argument("--actor", required=True, help="operator:<name>")
    resume_cmd.add_argument("--reason", required=True)
    return parser.parse_args(argv)


async def _run(args: argparse.Namespace) -> dict[str, Any]:
    from app.core.db import build_engine

    engine = build_engine()
    try:
        async with engine.connect() as session:
            if args.command == "status":
                return await _status(session)
            if args.command == "kill":
                if not args.confirm:
                    return {"status": "confirm_required"}
                wrote = await persist_kill(
                    session, pilot="operator", details={"manual": True}
                )
                if wrote:
                    alert(
                        "kill",
                        "Operator activated global kill",
                        event_key="global:operator",
                    )
                return {"status": "killed", "wrote": wrote}
            if not args.confirm:
                return {"status": "confirm_required"}
            await _append_operator_resume(session, actor=args.actor, reason=args.reason)
            return {"status": "resumed"}
    finally:
        await engine.dispose()


async def _status(session) -> dict[str, Any]:
    state = await global_kill_state(session)
    return {
        "status": "ok",
        "killed": state["killed"],
        "since": state["since"].isoformat() if state["since"] else None,
    }


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    result = asyncio.run(finish_alerts(_run(args)))
    print(json.dumps(result, ensure_ascii=False, default=str))
    return 0 if result.get("status") != "confirm_required" else 2


if __name__ == "__main__":
    raise SystemExit(main())
