"""Record stored KR intraday events for a manual KST day or time range."""

import argparse
import asyncio
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

from app.services.intraday_events.detect import KST, Policy

DEFAULT_POLICY = Path(__file__).resolve().parents[1] / "config/intraday_events_v1.toml"


def _instant(value: str) -> datetime:
    instant = datetime.fromisoformat(value)
    if instant.utcoffset() is None:
        raise argparse.ArgumentTypeError("Use ISO 8601 with an explicit UTC offset")
    return instant


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    window = parser.add_mutually_exclusive_group(required=True)
    window.add_argument("--day", type=date.fromisoformat)
    window.add_argument("--start", type=_instant)
    parser.add_argument("--end", type=_instant)
    parser.add_argument("--policy", type=Path, default=DEFAULT_POLICY)
    parser.add_argument("--book-tape", type=Path)
    args = parser.parse_args()
    if args.day is not None:
        if args.end is not None:
            parser.error("--end is only used with --start")
        args.start = datetime.combine(args.day, time.min, KST)
        args.end = args.start + timedelta(days=1)
    if args.end is None or args.end <= args.start or args.start >= datetime.now(UTC):
        parser.error("Provide a nonempty time range starting in the past")
    return args


async def run(args: argparse.Namespace) -> None:
    from app.core.db import AsyncSessionLocal
    from app.services.intraday_events.recorder import record_day

    policy = Policy.load(args.policy)
    detected = datetime.now(UTC)
    day = args.start.astimezone(KST).date()
    async with AsyncSessionLocal() as db:
        while (opened := datetime.combine(day, time.min, KST)) < min(
            args.end, detected
        ):
            async with db.begin():
                lines = await record_day(
                    db,
                    day,
                    max(args.start, opened),
                    min(args.end, opened + timedelta(days=1)),
                    detected,
                    policy,
                    args.book_tape,
                )
            for line in lines:
                print(line)
            day += timedelta(days=1)


if __name__ == "__main__":
    asyncio.run(run(parse_args()))
