"""Plan a manual KR intraday recorder range."""

import argparse
import sys
from datetime import UTC, date, datetime, time, timedelta

from app.services.intraday_events.recorder import KST, plan_ranges


def _instant(value: str) -> datetime:
    instant = datetime.fromisoformat(value)
    if instant.utcoffset() is None:
        raise argparse.ArgumentTypeError("Use ISO 8601 with an explicit UTC offset")
    return instant


def main(argv: list[str] | None = None, *, invoked_at: datetime | None = None) -> int:
    invoked_at = invoked_at or datetime.now(UTC)
    parser = argparse.ArgumentParser(description=__doc__)
    window = parser.add_mutually_exclusive_group(required=True)
    window.add_argument("--day", type=date.fromisoformat)
    window.add_argument("--start", type=_instant)
    parser.add_argument("--end", type=_instant)
    args = parser.parse_args(argv)
    if args.day is not None:
        if args.end is not None:
            parser.error("--end is only used with --start")
        args.start = datetime.combine(args.day, time.min, KST)
        args.end = args.start + timedelta(days=1)
    if args.end is None or args.end <= args.start or args.start >= invoked_at:
        parser.error("Provide a nonempty time range starting in the past")

    print("capture_unavailable", file=sys.stderr)
    for start, end in plan_ranges(args.start, args.end, invoked_at):
        partial = end < datetime.combine(
            start.date() + timedelta(days=1), time.min, KST
        )
        print(
            f"{start.isoformat()} | {end.isoformat()} | {'partial' if partial else 'complete'}"
        )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
