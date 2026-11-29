#!/usr/bin/env python3
"""US premarket forward record (hk 7360): manual CLI, dry-run by default.

Forward-only research: it records what each candidate's price-only and
price-plus-event arms would have decided at a fixed decision time, then labels the
outcome once the window has closed. It places no orders and touches no broker.

Examples:
    uv run python -m scripts.us_premarket_forward record --date 2026-11-30 --slot pre
    uv run python -m scripts.us_premarket_forward record --date 2026-11-30 --slot pre --commit
    uv run python -m scripts.us_premarket_forward label --date 2026-11-30 --commit

Exit codes: 0 planned or written (or skipped as not a session), 2 refused (the
decision is in the future or the calendar cannot prove the session), 1 error.
Nothing is scheduled by this script; the Dagu copies are not registered.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, date, datetime

from app.core.cli import setup_logging_and_sentry
from app.core.db import AsyncSessionLocal
from app.services.us_premarket_forward import rules, service


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    record = sub.add_parser("record", help="plan (and with --commit write) one slot")
    record.add_argument("--date", required=True, type=date.fromisoformat)
    record.add_argument("--slot", required=True, choices=rules.SLOTS)
    record.add_argument("--commit", action="store_true", help="write signal rows")

    label = sub.add_parser("label", help="plan (and with --commit write) due labels")
    label.add_argument("--date", required=True, type=date.fromisoformat)
    label.add_argument(
        "--days-back",
        type=int,
        default=1,
        choices=range(1, 15),
        help="also label the previous N-1 calendar dates (catch-up, 1..14)",
    )
    label.add_argument("--commit", action="store_true", help="write label rows")
    return parser.parse_args(argv)


async def _run(args: argparse.Namespace, now: datetime) -> dict[str, object]:
    async with AsyncSessionLocal() as session:
        try:
            if args.command == "record":
                report = await service.record_slot(
                    session,
                    day=args.date,
                    slot=args.slot,
                    now=now,
                    commit=args.commit,
                )
            else:
                report = await service.label_window(
                    session,
                    end=args.date,
                    days=args.days_back,
                    now=now,
                    commit=args.commit,
                )
            if args.commit and report.get("status") == "planned":
                await session.commit()
            else:
                await session.rollback()
            return report
        except Exception:
            await session.rollback()
            raise


def _exit_code(report: dict[str, object]) -> int:
    status = report.get("status")
    if status == "refused":
        return 2
    return 0


def main(argv: list[str] | None = None, *, now: datetime | None = None) -> int:
    args = _parse_args(argv)
    setup_logging_and_sentry(service_name="us-premarket-forward")
    clock = now if now is not None else datetime.now(UTC)
    try:
        report = asyncio.run(_run(args, clock))
    except Exception as exc:  # noqa: BLE001 - one closed line for the operator
        print(json.dumps({"status": "error", "error_class": type(exc).__name__}))
        return 1
    print(json.dumps(report, sort_keys=True, default=str))
    return _exit_code(report)


if __name__ == "__main__":
    sys.exit(main())
