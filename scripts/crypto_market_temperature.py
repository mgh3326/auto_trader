"""Record settled Upbit KRW market temperature (dry-run unless --commit)."""

import argparse
import asyncio
import json
from datetime import UTC, date, datetime, timedelta

from app.services.crypto_market_temperature import (
    DEFINITION_VERSION,
    build_snapshot,
    insert_snapshot,
)


async def record(day: date | None, *, commit: bool) -> int:
    target = day or (datetime.now(UTC).date() - timedelta(days=1))
    if target >= datetime.now(UTC).date():
        print(json.dumps({"status": "refused", "reason": "not_settled_utc_day"}))
        return 2
    from app.core.db import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        snapshot = await build_snapshot(db, target)
        if snapshot is None:
            print(
                json.dumps(
                    {"status": "refused", "reason": "settled_inputs_unavailable"}
                )
            )
            return 2
        status = "dry_run"
        if commit:
            if not await insert_snapshot(db, snapshot):
                print(
                    json.dumps(
                        {
                            "status": "already_recorded",
                            "session_date": target.isoformat(),
                            "definition_version": DEFINITION_VERSION,
                        }
                    )
                )
                return 0
            await db.commit()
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
