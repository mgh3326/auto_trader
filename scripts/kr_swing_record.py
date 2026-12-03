"""Manual KR 200-session swing record and label (hk 8231).

    python -m scripts.kr_swing_record record [--date YYYY-MM-DD] [--commit]
    python -m scripts.kr_swing_record label [--run-date YYYY-MM-DD] [--commit]

``record`` defaults to the previous KRX session before today (KST). A session
is recorded only once it is settled (strictly before today). ``label`` writes an
outcome row only when its horizon is settled. Both are dry-run unless
``--commit`` is passed. Exit codes: 0 done, 2 refused with a closed reason.

The schedule is not registered here; see deploy/dagu/at-kr-swing/.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import date

from app.core.timezone import today_kst
from app.services.kr_swing.pipeline import (
    SwingRefused,
    plan_labels,
    plan_session,
)
from app.services.kr_swing.store import insert_outcomes, insert_signals
from app.services.market_events.session_calendar import previous_trading_session


async def _record(day: date | None, *, commit: bool) -> int:
    from app.core.db import AsyncSessionLocal

    run_day = today_kst()
    target = day or previous_trading_session("kr", run_day)
    if target is None:
        print(json.dumps({"status": "refused", "reason": "calendar_unknown"}))
        return 2
    async with AsyncSessionLocal() as session:
        try:
            plan = await plan_session(session, target, run_day=run_day)
        except SwingRefused as exc:
            print(
                json.dumps(
                    {
                        "status": "refused",
                        "reason": exc.code,
                        "session_date": target.isoformat(),
                    }
                )
            )
            return 2
        inserted = 0
        if commit:
            inserted = await insert_signals(session, plan.records)
            await session.commit()
        print(
            json.dumps(
                {
                    "status": "committed" if commit else "dry_run",
                    "session_date": target.isoformat(),
                    "planned": len(plan.records),
                    "inserted": inserted,
                    "counts": plan.counts,
                },
                sort_keys=True,
            )
        )
    return 0


async def _label(run_day: date | None, *, commit: bool) -> int:
    from app.core.db import AsyncSessionLocal

    current = run_day or today_kst()
    async with AsyncSessionLocal() as session:
        plans = await plan_labels(session, run_day=current)
        inserted = 0
        if commit:
            for plan in plans:
                inserted += await insert_outcomes(session, plan.signal_id, plan.rows)
            await session.commit()
        print(
            json.dumps(
                {
                    "status": "committed" if commit else "dry_run",
                    "run_date": current.isoformat(),
                    "signals_with_rows": len(plans),
                    "planned_rows": sum(len(plan.rows) for plan in plans),
                    "inserted": inserted,
                },
                sort_keys=True,
            )
        )
    return 0


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    record = sub.add_parser("record", help="record signal rows for one session")
    record.add_argument("--date", type=date.fromisoformat, default=None)
    label = sub.add_parser("label", help="write settled outcome rows")
    label.add_argument("--run-date", type=date.fromisoformat, default=None)
    for command in (record, label):
        group = command.add_mutually_exclusive_group()
        group.add_argument("--commit", action="store_true")
        group.add_argument("--dry-run", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse(argv)
    commit = bool(args.commit)
    if args.command == "record":
        return asyncio.run(_record(args.date, commit=commit))
    return asyncio.run(_label(args.run_date, commit=commit))


if __name__ == "__main__":
    sys.exit(main())
