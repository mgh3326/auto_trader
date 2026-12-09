"""Record a closed KR or US session (preview unless --commit is supplied)."""

import argparse
import asyncio
import json
from datetime import date

from app.services.market_events.session_calendar import Market
from app.services.technical_rating_store import record_session


async def run(market: Market, day: date, *, commit: bool) -> int:
    from app.core.db import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        eligible = await record_session(db, market, day, commit=commit)
    status = (
        ("recorded_or_already_present" if commit else "preview")
        if eligible
        else "settled_inputs_unavailable"
    )
    print(
        json.dumps(
            {
                "status": status,
                "market": market,
                "session_date": day.isoformat(),
                "eligible": eligible,
            }
        )
    )
    return 0 if eligible else 2


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market", required=True, choices=("kr", "us"))
    parser.add_argument("--date", required=True, type=date.fromisoformat)
    parser.add_argument("--commit", action="store_true")
    args = parser.parse_args()
    return asyncio.run(run(args.market, args.date, commit=args.commit))


if __name__ == "__main__":
    raise SystemExit(main())
