"""Operate the manually confirmed Upbit P1 pilot."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from uuid import UUID

from app.services.upbit_execution_pilot import (
    ENABLE,
    assert_limits,
    now,
    run_once,
    settle_handoff,
)
from app.services.upbit_execution_pilot_journal import Journal


async def _operate(
    command: str, *, confirm: bool, signal: str | None, proposal: UUID | None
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
    return await run_once(journal, account=account, confirm=confirm)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command", choices=("enroll", "run-once", "status", "kill", "settle-handoff")
    )
    parser.add_argument("--confirm", action="store_true")
    parser.add_argument("--signal")
    parser.add_argument("--proposal", type=UUID)
    args = parser.parse_args()
    if args.command == "settle-handoff" and not (args.signal and args.proposal):
        parser.error("settle-handoff requires --signal and --proposal")
    assert_limits()
    if args.command == "run-once" and (
        os.environ.get(ENABLE) != "true" or not args.confirm
    ):
        print(json.dumps({"state": "dry_run"}))
        return 0
    if args.command == "enroll" and not args.confirm:
        parser.exit(1, "Enrollment requires --confirm\n")
    print(
        json.dumps(
            asyncio.run(
                _operate(
                    args.command,
                    confirm=args.confirm,
                    signal=args.signal,
                    proposal=args.proposal,
                )
            )
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
