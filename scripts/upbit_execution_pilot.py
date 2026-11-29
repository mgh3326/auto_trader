"""Run the manual P1 pilot from its enrolled operating-system account."""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import os
from contextlib import closing
from pathlib import Path

from app.services.upbit_execution_pilot import ENABLE, Journal, assert_limits, run_once


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("enroll", "run-once", "status", "kill"))
    parser.add_argument("--confirm", action="store_true")
    args = parser.parse_args()
    assert_limits()
    if args.command == "run-once" and (
        os.environ.get(ENABLE) != "true" or not args.confirm
    ):
        print(json.dumps({"state": "dry_run"}))
        return 0

    directory = Path.home() / ".local" / "state" / "auto_trader" / "upbit-p1"
    path = directory / "journal.sqlite3"
    if args.command in {"enroll", "run-once"}:
        from app.services.strategy_sleeves.account_binding import (
            configured_upbit_account_ref,
        )

        account = configured_upbit_account_ref()
        if not account:
            parser.exit(1, "Account fingerprint unavailable\n")
        if args.command == "enroll":
            if not args.confirm:
                parser.exit(1, "Enrollment requires --confirm\n")
            directory.mkdir(mode=0o700, parents=True, exist_ok=False)
            with closing(Journal(path, initialize=True)) as journal:
                journal.append("enrolled", account_ref=account)
            return 0
        if not directory.is_dir():
            parser.exit(1, "Pilot journal unavailable\n")
        with (directory / "runner.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                parser.exit(1, "Pilot runner already active\n")
            with closing(Journal(path)) as journal:
                result = asyncio.run(
                    run_once(journal, account=account, confirm=args.confirm)
                )
    else:
        with closing(Journal(path)) as journal:
            result = (
                journal.append("kill")
                if args.command == "kill"
                else {"killed": journal.killed(), "events": journal.events()}
            )
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
