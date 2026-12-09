"""Record settled KR market temperature. Omit --date to use the prior session."""

from __future__ import annotations

import argparse
import asyncio
import json
from datetime import date

from app.core.timezone import today_kst
from app.services.kr_market_temperature import (
    DEFINITION_VERSION,
    build_snapshot,
    insert_snapshot,
    snapshot_exists,
)
from app.services.market_events.session_calendar import (
    is_trading_session,
    previous_trading_session,
)


def _already_recorded(day: date) -> int:
    print(
        json.dumps(
            {
                "status": "already_recorded",
                "session_date": day.isoformat(),
                "definition_version": DEFINITION_VERSION,
            }
        )
    )
    return 0


async def record(day: date | None, *, commit: bool) -> int:
    today = today_kst()
    previous = previous_trading_session("kr", today)
    target = day or previous
    if previous is None or target is None:
        print(json.dumps({"status": "refused", "reason": "calendar_unknown"}))
        return 2
    if target > previous or not is_trading_session("kr", target):
        print(json.dumps({"status": "refused", "reason": "not_settled_session"}))
        return 2

    from app.core.db import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        if commit and await snapshot_exists(db, target):
            return _already_recorded(target)
        snapshot = await build_snapshot(
            db, target, backfilled=target < previous, require_complete=commit
        )
        if snapshot is None:
            reason = "collection_incomplete" if commit else "settled_inputs_unavailable"
            print(json.dumps({"status": "refused", "reason": reason}))
            return 2
        status = "dry_run"
        if commit:
            inserted = await insert_snapshot(db, snapshot)
            await db.commit()
            if not inserted:
                return _already_recorded(target)
            status = "committed"
        print(json.dumps({"status": status, **snapshot}, default=str, sort_keys=True))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", type=date.fromisoformat)
    parser.add_argument("--commit", action="store_true")
    args = parser.parse_args()
    return asyncio.run(record(args.date, commit=args.commit))


if __name__ == "__main__":
    raise SystemExit(main())
