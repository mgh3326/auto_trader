#!/usr/bin/env python3
"""Collect the KRX daily short-selling cross-section for a date or a range (hk 7302).

Dry-run is the default and never opens a database session. ``--commit`` inserts new
rows only, one session at a time, and only for the full cross-section: a one-market
commit is refused because a half day cannot be corrected later (the table is
insert-only). An existing (symbol, session_date) row is never overwritten.

Every screen request, including the one referer GET, is spaced by
``--min-interval-seconds`` (floor 1.0). Weekend dates are skipped. A holiday or an
unpublished session comes back as ``no_rows`` and writes nothing.

Exit codes: 0 ok, 1 fetch/parse failure or cross-market overlap in any session,
4 a single requested session returned no rows (nothing written). No credential is
read: the screen needs none.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from datetime import UTC, date, datetime, timedelta
from typing import Any

from app.services.krx_short_daily.client import KrxShortClient
from app.services.krx_short_daily.collector import (
    EXIT_FAILED,
    EXIT_NO_ROWS,
    EXIT_OK,
    collect_short_daily,
)
from app.services.krx_short_daily.spec import MARKETS

logger = logging.getLogger(__name__)
MIN_INTERVAL_FLOOR = 1.0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Collect the KRX daily short-selling cross-section (dry-run default)."
    )
    parser.add_argument(
        "--date", type=date.fromisoformat, help="One session (YYYY-MM-DD)."
    )
    parser.add_argument(
        "--from-date", type=date.fromisoformat, help="Range start (inclusive)."
    )
    parser.add_argument(
        "--to-date", type=date.fromisoformat, help="Range end (inclusive)."
    )
    parser.add_argument(
        "--market",
        choices=MARKETS,
        default=None,
        help="Dry-run one market only (a commit needs both markets).",
    )
    parser.add_argument(
        "--min-interval-seconds",
        type=float,
        default=2.0,
        help=f"Minimum gap between every screen request (floor {MIN_INTERVAL_FLOOR}).",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run", action="store_true", help="Fetch and print (default)."
    )
    mode.add_argument("--commit", action="store_true", help="Insert new rows.")
    args = parser.parse_args(argv)
    if args.date is not None:
        if args.from_date or args.to_date:
            parser.error("use --date alone or --from-date with --to-date")
        args.from_date = args.to_date = args.date
    elif not (args.from_date and args.to_date):
        parser.error("give --date, or both --from-date and --to-date")
    if args.from_date > args.to_date:
        parser.error("--from-date must not be after --to-date")
    if args.min_interval_seconds < MIN_INTERVAL_FLOOR:
        parser.error(f"--min-interval-seconds must be at least {MIN_INTERVAL_FLOOR}")
    if args.commit and args.market:
        # A one-market session written today would look like a complete day and cannot
        # be corrected later. Commit only the full cross-section.
        parser.error("--commit needs both markets; drop --market to commit")
    args.dry_run = not args.commit
    args.markets = (args.market,) if args.market else MARKETS
    return args


def session_dates(start: date, end: date) -> list[date]:
    """Weekdays from start to end inclusive; weekend requests are never sent."""
    days = (start + timedelta(days=offset) for offset in range((end - start).days + 1))
    return [day for day in days if day.weekday() < 5]


class RequestPacer:
    """Awaited by the client before every screen request, so every request is spaced.

    The sleep is injectable for tests. The first request of a run is not delayed.
    """

    def __init__(self, *, min_interval: float, sleep: Any = asyncio.sleep) -> None:
        self._min_interval = min_interval
        self._sleep = sleep
        self._last: float | None = None

    async def __call__(self) -> None:
        loop = asyncio.get_running_loop()
        if self._last is not None:
            wait = self._min_interval - (loop.time() - self._last)
            if wait > 0:
                await self._sleep(wait)
        self._last = loop.time()


def _json_default(value: Any) -> str:
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError(f"cannot serialize {type(value).__name__}")


def _combined_exit(codes: list[int], *, single_day: bool) -> int:
    if EXIT_FAILED in codes:
        return EXIT_FAILED
    if single_day and codes == [EXIT_NO_ROWS]:
        return EXIT_NO_ROWS
    return EXIT_OK


async def run(args: argparse.Namespace) -> int:
    dates = session_dates(args.from_date, args.to_date)
    codes: list[int] = []
    pacer = RequestPacer(min_interval=args.min_interval_seconds)
    async with KrxShortClient(pace=pacer) as client:
        for session_date in dates:
            try:
                if args.commit:
                    from app.core.db import AsyncSessionLocal

                    async with AsyncSessionLocal() as session:
                        result = await collect_short_daily(
                            session_date=session_date,
                            markets=args.markets,
                            client=client,
                            session=session,
                        )
                        if result["status"] == "ok":
                            await session.commit()
                else:
                    result = await collect_short_daily(
                        session_date=session_date, markets=args.markets, client=client
                    )
            except Exception as exc:  # noqa: BLE001 - report the class only
                logger.error(
                    "KRX short-selling collection failed: %s", type(exc).__name__
                )
                result = {
                    "status": "failed",
                    "exit_code": EXIT_FAILED,
                    "session_date": session_date,
                }
            codes.append(int(result["exit_code"]))
            print(json.dumps(result, ensure_ascii=False, default=_json_default))
    return _combined_exit(codes, single_day=len(dates) == 1)


def main() -> int:
    args = parse_args()
    from app.core.cli import setup_logging_and_sentry

    setup_logging_and_sentry(service_name="collect_krx_short_daily")
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
