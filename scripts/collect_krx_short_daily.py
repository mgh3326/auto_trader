#!/usr/bin/env python3
"""Collect the KRX daily short-selling cross-section for a date or a range (hk 7302).

Dry-run is the default and never opens a database session. ``--commit`` inserts new
rows only, one session at a time; an existing (symbol, session_date) row is never
overwritten. Requests are throttled (``--min-interval-seconds``, floor 1.0) and
weekend dates are skipped; a holiday that the screen answers with no rows is
reported as ``no_rows`` and nothing is written for it.

Exit codes: 0 ok, 1 fetch/parse failure in any session, 4 a single requested session
returned no rows (nothing written). No credential is read: the screen needs none.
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
        help="Limit to one market (default: both).",
    )
    parser.add_argument(
        "--min-interval-seconds",
        type=float,
        default=2.0,
        help=f"Minimum gap between screen requests (floor {MIN_INTERVAL_FLOOR}).",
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
    args.dry_run = not args.commit
    args.markets = (args.market,) if args.market else MARKETS
    return args


def session_dates(start: date, end: date) -> list[date]:
    """Weekdays from start to end inclusive; weekend requests are never sent."""
    days = (start + timedelta(days=offset) for offset in range((end - start).days + 1))
    return [day for day in days if day.weekday() < 5]


class ThrottledClient:
    """Enforces a minimum gap between screen requests; the sleep is injectable."""

    def __init__(
        self, client: Any, *, min_interval: float, sleep: Any = asyncio.sleep
    ) -> None:
        self._client = client
        self._min_interval = min_interval
        self._sleep = sleep
        self._last: float | None = None

    async def fetch_day(self, market: str, session_date: date) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        if self._last is not None:
            wait = self._min_interval - (loop.time() - self._last)
            if wait > 0:
                await self._sleep(wait)
        self._last = loop.time()
        return await self._client.fetch_day(market, session_date)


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
    client = ThrottledClient(KrxShortClient(), min_interval=args.min_interval_seconds)
    dates = session_dates(args.from_date, args.to_date)
    codes: list[int] = []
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
            logger.error("KRX short-selling collection failed: %s", type(exc).__name__)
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
