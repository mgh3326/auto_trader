"""Build or verify a settled market's sector-strength snapshot on demand."""

from __future__ import annotations

import argparse
import asyncio
import json
from datetime import UTC, datetime

from sqlalchemy import text

from app.schemas.invest_sector_strength import SectorStrengthMarket
from app.services import invest_sector_strength as strength


async def _verify(market: str) -> int:
    from app.core.db import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        await strength._begin_read_only(db)
        cutoff = datetime.now(UTC)
        settled_through = strength._settled_through(market, cutoff)
        if settled_through is None:
            print(
                json.dumps({"market": market, "state": "session_calendar_unavailable"})
            )
            return 1
        stored_view = await strength._read_daily(db, market)
        stored_pit = await strength._read_daily(
            db, market, known_at=cutoff, settled_through=settled_through
        )
        if stored_view is None or stored_pit is None:
            print(json.dumps({"market": market, "state": "missing_snapshot"}))
            return 1

        rows = await db.execute(text(strength._MARKET_SQL[market]))
        live_view = strength._build_market(market, rows.mappings().all())
        live_pit = await strength._compute(db, market, cutoff, settled_through)
        view_equal = SectorStrengthMarket.model_validate(stored_view) == live_view
        pit_equal = strength._SNAPSHOT_ADAPTER.validate_python(stored_pit) == live_pit
        print(
            json.dumps(
                {
                    "market": market,
                    "cutoff": cutoff.isoformat(),
                    "settled_through": settled_through.isoformat(),
                    "view_equal": view_equal,
                    "pit_equal": pit_equal,
                }
            )
        )
        return 0 if view_equal and pit_equal else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("build", "verify"))
    parser.add_argument("--market", choices=("kr", "us"), required=True)
    args = parser.parse_args()
    if args.action == "verify":
        return asyncio.run(_verify(args.market))
    session_date = asyncio.run(strength.refresh_sector_strength_daily(args.market))
    print(
        json.dumps(
            {"market": args.market, "inserted_session": session_date}, default=str
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
