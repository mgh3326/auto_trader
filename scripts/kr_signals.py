"""Manual KR confirmed daily signals (hk 8600).

    python -m scripts.kr_signals [--date YYYY-MM-DD] [--commit]

Computes the three v1 signals (52-week-high proximity, volume surge, relative
strength) for one settled KRX session over every active KOSPI/KOSDAQ ``STOCK``
and prints a JSON summary. The default is a dry run that writes nothing. A
commit appends one run row, any definition not yet stored, and the events not
already captured for that session; a re-run never rewrites a first capture.

``--date`` defaults to the latest settled KRX session. A past session may be
named for a comparison run; such a run is marked ``backfilled``. A session that
is not yet settled, not a trading day, or whose collection is too incomplete is
refused with a closed reason (exit code 2).

The schedule is not registered here; see deploy/dagu/at-kr-signals/.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import Counter
from datetime import date

from app.core.timezone import today_kst
from app.services.kr_signals.definitions import (
    DEFINITIONS_V1,
    definition_versions,
)
from app.services.kr_signals.pipeline import (
    UNIVERSE_BASIS,
    SignalsRefused,
    plan_session,
)
from app.services.kr_signals.store import (
    DefinitionDrift,
    ensure_definitions,
    insert_events,
    insert_run,
)
from app.services.market_events.session_calendar import previous_trading_session


def _refusal(reason: str, day: date | None) -> int:
    payload: dict[str, object] = {"status": "refused", "reason": reason}
    if day is not None:
        payload["session_date"] = day.isoformat()
    print(json.dumps(payload, sort_keys=True))
    return 2


async def _run(day: date | None, *, commit: bool) -> int:
    from app.core.db import AsyncSessionLocal

    run_day = today_kst()
    target = day or previous_trading_session("kr", run_day)
    if target is None:
        return _refusal("calendar_unknown", None)
    async with AsyncSessionLocal() as session:
        try:
            plan = await plan_session(session, target, run_day=run_day)
        except SignalsRefused as exc:
            return _refusal(exc.code, target)
        planned = Counter(
            f"{event.signal}.{event.stage}" for event in plan.result.events
        )
        summary: dict[str, object] = {
            "status": "dry_run",
            "session_date": target.isoformat(),
            "backfilled": plan.backfilled,
            "definition_versions": definition_versions(),
            "universe_basis": UNIVERSE_BASIS,
            "input_basis_at": _iso(plan.result.input_basis_at),
            "last_good_receipt_at": _iso(plan.result.last_good_receipt_at),
            "counts": plan.counts,
            "planned_events": dict(sorted(planned.items())),
        }
        if commit:
            try:
                await ensure_definitions(session, DEFINITIONS_V1)
            except DefinitionDrift as exc:
                await session.rollback()
                return _refusal(f"definition_drift: {exc}", target)
            run_id, computed_at = await insert_run(
                session,
                session_date=target,
                input_basis_at=plan.result.input_basis_at,
                last_good_receipt_at=plan.result.last_good_receipt_at,
                definition_versions=definition_versions(),
                backfilled=plan.backfilled,
                universe_basis=UNIVERSE_BASIS,
                counts=plan.counts,
                undeterminable=plan.result.undeterminable,
            )
            inserted = await insert_events(
                session,
                run_id=run_id,
                session_date=target,
                first_captured_at=computed_at,
                definition_versions=definition_versions(),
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


def _iso(value: object) -> str | None:
    return value.isoformat() if hasattr(value, "isoformat") else None


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--date", type=date.fromisoformat, default=None)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--commit", action="store_true")
    group.add_argument("--dry-run", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse(argv)
    return asyncio.run(_run(args.date, commit=bool(args.commit)))


if __name__ == "__main__":
    sys.exit(main())
