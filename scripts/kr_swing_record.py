"""Manual KR 200-session swing record and label (hk 8231).

    python -m scripts.kr_swing_record record [--date YYYY-MM-DD] [--commit]
    python -m scripts.kr_swing_record label [--run-date YYYY-MM-DD] [--commit]

``record`` defaults to the previous KRX session before today (KST). A commit is
accepted only for the current forward session (the most recent settled session,
on or after FORWARD_START); a dry run may inspect any settled session. A session
is refused as ``collection_incomplete`` until every active symbol has a settled
bar or a documented no-bar disposition. Each rule and session is claimed once,
so a re-run writes zero rows. ``label`` stores each signal's next-open decision
once and publishes its horizon rows as they settle; it refuses a run date later
than today. Exit codes: 0 done, 2 refused with a closed reason.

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
    FORWARD_START,
    SwingRefused,
    plan_labels,
    plan_session,
    publish_items,
)
from app.services.kr_swing.rules import RULE_VERSION
from app.services.kr_swing.store import (
    claim_session,
    insert_outcomes,
    insert_signals,
    store_entry,
)
from app.services.market_events.session_calendar import previous_trading_session


def commit_refusal(target: date, run_day: date, previous: date | None) -> str | None:
    """Closed reason a commit must be refused, or None when it may write."""
    if previous is None:
        return "calendar_unknown"
    if target != previous:
        return "not_current_forward_session"
    if target < FORWARD_START:
        return "before_forward_start"
    if target >= run_day:
        return "session_not_settled"
    return None


def label_refusal(run_day: date, today: date) -> str | None:
    """Closed reason a label run must be refused, or None."""
    return "run_date_in_future" if run_day > today else None


async def _record(day: date | None, *, commit: bool) -> int:
    from app.core.db import AsyncSessionLocal

    run_day = today_kst()
    previous = previous_trading_session("kr", run_day)
    target = day or previous
    if target is None:
        print(json.dumps({"status": "refused", "reason": "calendar_unknown"}))
        return 2
    if commit:
        reason = commit_refusal(target, run_day, previous)
        if reason is not None:
            print(
                json.dumps(
                    {
                        "status": "refused",
                        "reason": reason,
                        "session_date": target.isoformat(),
                    }
                )
            )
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
        status = "dry_run"
        if commit:
            claimed = await claim_session(session, RULE_VERSION, target, plan.counts)
            if claimed:
                inserted = await insert_signals(session, plan.records)
                status = "committed"
            else:
                status = "already_recorded"
            await session.commit()
        print(
            json.dumps(
                {
                    "status": status,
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

    today = today_kst()
    current = run_day or today
    reason = label_refusal(current, today)
    if reason is not None:
        print(
            json.dumps(
                {"status": "refused", "reason": reason, "run_date": current.isoformat()}
            )
        )
        return 2
    async with AsyncSessionLocal() as session:
        plans = await plan_labels(session, run_day=current)
        inserted = 0
        planned_rows = 0
        for plan in plans:
            decision = plan.stored if plan.stored is not None else plan.planned
            if plan.stored is None and commit:
                first = plan.forward[0]
                decision = await store_entry(
                    session,
                    plan.signal_id,
                    plan.planned,
                    entry_session=first.session,
                    evidence_at=max(plan.signal_item.ingested, first.ingested),
                )
            items = publish_items(plan, decision)
            planned_rows += len(items)
            if commit:
                inserted += await insert_outcomes(session, plan.signal_id, items)
        if commit:
            await session.commit()
        print(
            json.dumps(
                {
                    "status": "committed" if commit else "dry_run",
                    "run_date": current.isoformat(),
                    "signals_labelled": len(plans),
                    "planned_rows": planned_rows,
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
    label = sub.add_parser("label", help="publish settled outcome rows")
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
