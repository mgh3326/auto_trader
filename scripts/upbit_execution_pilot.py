"""Operate the manually confirmed Upbit P1 pilot."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from uuid import UUID

from app.services.pilot_safety.level_plan_pick import LevelPlanRefused
from app.services.upbit_execution_pilot import (
    ENABLE,
    assert_limits,
    now,
    pick_level_plan,
    run_once,
    settle_handoff,
)
from app.services.upbit_execution_pilot_journal import Journal


async def _operate(
    command: str,
    *,
    confirm: bool,
    signal: str | None,
    proposal: UUID | None,
    level_plan_id: int | None = None,
) -> dict:
    journal = Journal()
    if command == "kill":
        return await journal.append("kill", at=now())
    if command == "status":
        events = await journal.events()
        return {
            "killed": any(event["kind"] == "kill" for event in events),
            "events": events,
        }

    from app.services.strategy_sleeves.account_binding import (
        configured_upbit_account_ref,
    )

    account = configured_upbit_account_ref()
    if not account:
        return {"state": "account_mismatch"}
    if command == "settle-handoff" and signal is not None and proposal is not None:
        return await settle_handoff(
            journal, account=account, signal=signal, proposal_id=proposal
        )
    if command == "enroll":
        return await journal.enroll(account, at=now())
    if level_plan_id is not None:
        return await run_once(
            journal, account=account, confirm=confirm, level_plan_id=level_plan_id
        )
    return await run_once(journal, account=account, confirm=confirm)


async def _dry_run(level_plan_id: int | None) -> dict:
    """Dry run: no journal, broker or account read; a plan id is checked (hk 8442)."""
    if level_plan_id is None:
        return {"state": "dry_run"}
    try:
        pick = await pick_level_plan(level_plan_id)
    except LevelPlanRefused as refused:
        return {"state": "level_plan_refused", "reason": refused.reason}
    except Exception:  # noqa: BLE001 - reported like run_once, without details.
        return {"state": "level_plan_refused", "reason": "plan_unreadable"}
    return {
        "state": "dry_run",
        "market": pick.symbol,
        "buy_limit_price": None
        if pick.buy_limit_price is None
        else str(pick.buy_limit_price),
        **pick.report(),
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command", choices=("enroll", "run-once", "status", "kill", "settle-handoff")
    )
    parser.add_argument("--confirm", action="store_true")
    parser.add_argument("--signal")
    parser.add_argument("--proposal", type=UUID)
    # hk 8442: pick the entry market from one live ``upbit`` level plan.
    parser.add_argument("--level-plan-id", type=int)
    args = parser.parse_args(argv)
    if args.command == "settle-handoff" and not (args.signal and args.proposal):
        parser.error("settle-handoff requires --signal and --proposal")
    if args.level_plan_id is not None and args.command != "run-once":
        parser.error("--level-plan-id is only for run-once")
    if args.command == "enroll" and not args.confirm:
        parser.exit(1, "Enrollment requires --confirm\n")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    assert_limits()
    if args.command == "run-once" and (
        os.environ.get(ENABLE) != "true" or not args.confirm
    ):
        print(json.dumps(asyncio.run(_dry_run(args.level_plan_id))))
        return 0
    print(
        json.dumps(
            asyncio.run(
                _operate(
                    args.command,
                    confirm=args.confirm,
                    signal=args.signal,
                    proposal=args.proposal,
                    level_plan_id=args.level_plan_id,
                )
            )
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
