"""Preview or append KR research RSI(14) observations for a KST session day."""

import argparse
import asyncio
import json
from dataclasses import asdict
from datetime import UTC, date, datetime

from sqlalchemy import text

from app.services.research_candles.rsi_5m import (
    append_observations,
    observe_day,
    read_minutes,
)

_STORED_SYMBOLS = text(
    "SELECT DISTINCT symbol FROM research.kr_candles_1m WHERE session_date_kst = :day"
)


async def run(day: date, symbols: list[str] | None, *, commit: bool) -> None:
    from app.core.db import AsyncSessionLocal

    as_of = datetime.now(UTC)
    async with AsyncSessionLocal() as session, session.begin():
        if not commit:
            await session.execute(text("SET TRANSACTION READ ONLY"))
        if symbols is None:
            symbols = sorted(
                (await session.execute(_STORED_SYMBOLS, {"day": day})).scalars().all()
            )
        minutes = await read_minutes(session, day, symbols, as_of)
        observations = observe_day(minutes, as_of=as_of)
        inserted = await append_observations(session, observations) if commit else 0

    report = {
        "session_date_kst": day.isoformat(),
        "as_of": as_of.isoformat(),
        "dry_run": not commit,
        "observations": [asdict(row) for row in observations],
        "inserted": inserted,
        "already_present": len(observations) - inserted if commit else 0,
    }
    print(json.dumps(report, default=lambda value: value.isoformat()))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--date", required=True, type=date.fromisoformat, help="KST YYYY-MM-DD"
    )
    parser.add_argument(
        "--symbols",
        nargs="+",
        metavar="SYMBOL",
        help="KR symbols to record; default: every symbol with stored "
        "session minutes that day",
    )
    parser.add_argument(
        "--commit", action="store_true", help="Append rows to the research table"
    )
    args = parser.parse_args()
    symbols = sorted(set(args.symbols)) if args.symbols else None
    asyncio.run(run(args.date, symbols, commit=args.commit))


if __name__ == "__main__":
    main()
