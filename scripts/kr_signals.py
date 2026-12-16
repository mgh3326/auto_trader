"""Manual coin confirmed daily signals and KR intraday provisional signals.

    python -m scripts.kr_signals --market coin [--date YYYY-MM-DD] [--commit]
    python -m scripts.kr_signals --provisional [--as-of ISO8601_WITH_OFFSET] [--commit]

KR confirmed daily signals moved to barlab (hk 8968,
``decision/2026-12-14/at-signals-screeners-to-barlab``): ``--market kr`` is
accepted only with ``--provisional``. Coin confirmed signals still run here —
their rules move in a later phase. A commit appends one run row, any definition
not yet stored, and the events not already captured for that session; a re-run
never rewrites a first capture.

``--date`` defaults to the previous UTC day for coin. A past session may be
named for a comparison run; such a run is marked ``backfilled``. A session that
is not yet settled or whose collection is too incomplete is refused with a
closed reason (exit code 2).

The schedule is not registered here.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import Counter
from datetime import UTC, date, datetime, timedelta

from app.core.timezone import KST
from app.services.kr_signals import coin
from app.services.kr_signals.definitions import DEFINITIONS_V1
from app.services.kr_signals.intraday import COLLECTION_GRACE, plan_intraday
from app.services.kr_signals.pipeline import SignalsRefused
from app.services.kr_signals.store import (
    DefinitionDrift,
    ensure_definitions,
    insert_events,
    insert_provisional,
    insert_run,
)


def _refusal(reason: str, day: date | None) -> int:
    payload: dict[str, object] = {"status": "refused", "reason": reason}
    if day is not None:
        payload["session_date"] = day.isoformat()
    print(json.dumps(payload, sort_keys=True))
    return 2


async def _run(day: date | None, *, commit: bool) -> int:
    from app.core.db import AsyncSessionLocal

    run_day = datetime.now(UTC).date()
    target = day or run_day - timedelta(days=1)
    async with AsyncSessionLocal() as session:
        try:
            plan = await coin.plan_session(session, target, today=run_day)
        except SignalsRefused as exc:
            return _refusal(exc.code, target)
        versions = {
            name: definition.version for name, definition in plan.definitions.items()
        }
        planned = Counter(
            f"{event.signal}.{event.stage}" for event in plan.result.events
        )
        summary: dict[str, object] = {
            "status": "dry_run",
            "session_date": target.isoformat(),
            "backfilled": plan.backfilled,
            "definition_versions": versions,
            "universe_basis": coin.UNIVERSE_BASIS,
            "input_basis_at": _iso(plan.result.input_basis_at),
            "last_good_receipt_at": _iso(plan.result.last_good_receipt_at),
            "counts": plan.counts,
            "planned_events": dict(sorted(planned.items())),
        }
        if commit:
            try:
                await ensure_definitions(session, plan.definitions, market="coin")
            except DefinitionDrift as exc:
                await session.rollback()
                return _refusal(f"definition_drift: {exc}", target)
            run_id, computed_at = await insert_run(
                session,
                session_date=target,
                input_basis_at=plan.result.input_basis_at,
                last_good_receipt_at=plan.result.last_good_receipt_at,
                definition_versions=versions,
                backfilled=plan.backfilled,
                universe_basis=coin.UNIVERSE_BASIS,
                counts=plan.counts,
                undeterminable=plan.result.undeterminable,
            )
            inserted = await insert_events(
                session,
                run_id=run_id,
                session_date=target,
                first_captured_at=computed_at,
                definition_versions=versions,
                events=plan.result.events,
            )
            await session.commit()
            summary.update(
                {
                    "status": "committed",
                    "run_id": run_id,
                    "computed_at": computed_at.isoformat(),
                    "events_inserted": inserted,
                    "events_already_captured": len(plan.result.events) - inserted,
                }
            )
        print(json.dumps(summary, sort_keys=True))
    return 0


async def _run_provisional(cutoff: datetime, *, commit: bool) -> int:
    from app.core.db import AsyncSessionLocal

    inserted = 0

    async with AsyncSessionLocal() as session:
        try:
            rows = await plan_intraday(session, cutoff)
            if commit:
                await ensure_definitions(session, {"vol": DEFINITIONS_V1["vol"]})
                inserted = await insert_provisional(session, rows)
                await session.commit()
        except SignalsRefused as exc:
            return _refusal(exc.code, cutoff.date())
        except DefinitionDrift as exc:
            return _refusal(f"definition_drift: {exc}", cutoff.date())
    counts = Counter(
        (row["venue"], row["stage"] or row["reason"] or row["status"]) for row in rows
    )
    summary = {
        "basis": "provisional",
        "status": "committed" if commit else "dry_run",
        "observed_at": cutoff.isoformat(timespec="minutes"),
        "evaluated_minute": (cutoff - COLLECTION_GRACE).isoformat(timespec="minutes"),
        "planned_counts": {
            f"{venue}.{outcome}": n for (venue, outcome), n in sorted(counts.items())
        },
    }
    if commit:
        summary.update(
            rows_inserted=inserted, rows_already_captured=len(rows) - inserted
        )
    print(json.dumps(summary, sort_keys=True))
    return 0


def _iso(value: object) -> str | None:
    return value.isoformat() if hasattr(value, "isoformat") else None


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--market", choices=("kr", "coin"), default="kr")
    parser.add_argument("--date", type=date.fromisoformat, default=None)
    parser.add_argument("--provisional", action="store_true")
    parser.add_argument("--as-of", type=datetime.fromisoformat)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--commit", action="store_true")
    group.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if not args.provisional and args.market == "kr":
        parser.error(
            "KR confirmed signals are written by barlab (hk 8968); "
            "use --provisional or --market coin"
        )
    if args.provisional and args.market == "coin":
        parser.error("--provisional requires --market kr")
    if args.provisional and args.date is not None:
        parser.error("--provisional uses --as-of instead of --date")
    if args.as_of is not None and not args.provisional:
        parser.error("--as-of requires --provisional")
    if args.as_of is not None and args.as_of.tzinfo is None:
        parser.error("--as-of requires a UTC offset")
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse(argv)
    if args.provisional:
        now = datetime.now(KST)
        cutoff = (args.as_of or now).astimezone(KST)
        if cutoff > now:
            return _refusal("future_cutoff", cutoff.date())
        return asyncio.run(_run_provisional(cutoff, commit=args.commit))
    return asyncio.run(_run(args.date, commit=bool(args.commit)))


if __name__ == "__main__":
    sys.exit(main())
