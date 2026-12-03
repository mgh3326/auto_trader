#!/usr/bin/env python3
"""Collect KOFIA FreeSIS daily statistics over its plain JSON API (hk 8200).

Series: ``market_funds`` (증시자금추이), ``credit_balance`` (신용공여 잔고 추이),
``securities_lending`` (대차거래추이). Manual lever. Dry-run is the default: it fetches,
parses and prints, and never opens a database session. ``--commit`` writes through
``app.services.kofia_freesis.store`` only. ``--backfill`` reads each series from its
documented start (requests are windowed and paced at least one second apart).

Exit codes: 0 all series ok, 1 any series failed, 2 bad input.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from datetime import date, timedelta
from typing import Any

from app.core.timezone import today_kst
from app.services.kofia_freesis.client import FreesisClient
from app.services.kofia_freesis.collector import collect
from app.services.kofia_freesis.series import ALL_SERIES, SeriesSpec

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2
DEFAULT_LOOKBACK_DAYS = 14


def _iso_date(raw: str) -> date:
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not a YYYY-MM-DD date: {raw}") from exc


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Collect KOFIA FreeSIS daily statistics (plain JSON API)."
    )
    parser.add_argument(
        "--series",
        default="all",
        help=f"Comma-separated names or 'all' ({', '.join(ALL_SERIES)}).",
    )
    parser.add_argument("--from", dest="from_date", type=_iso_date, default=None)
    parser.add_argument("--to", dest="to_date", type=_iso_date, default=None)
    parser.add_argument(
        "--backfill",
        action="store_true",
        help="Read each series from its documented start (cannot be combined with --from).",
    )
    parser.add_argument(
        "--sample", type=int, default=3, help="Parsed rows to print per series."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run", action="store_true", help="Fetch and report, no writes (default)."
    )
    mode.add_argument("--commit", action="store_true", help="Insert parsed rows.")
    args = parser.parse_args(argv)
    args.dry_run = not args.commit
    return args


def _usage_error(message: str) -> int:
    print(json.dumps({"error": message}, ensure_ascii=False))
    return EXIT_USAGE


def _select_series(raw: str) -> list[SeriesSpec] | None:
    if raw.strip() == "all":
        return list(ALL_SERIES.values())
    names = [item.strip() for item in raw.split(",") if item.strip()]
    if not names or any(name not in ALL_SERIES for name in names):
        return None
    return [ALL_SERIES[name] for name in dict.fromkeys(names)]


def _session_writer() -> Any:
    from app.core.db import AsyncSessionLocal
    from app.services.kofia_freesis.store import insert_rows

    async def write(spec: SeriesSpec, rows: list[dict[str, Any]]) -> int:
        async with AsyncSessionLocal() as session:
            try:
                inserted = await insert_rows(session, spec, rows)
                await session.commit()
            except Exception:
                await session.rollback()
                raise
        return inserted

    return write


async def run(args: argparse.Namespace) -> int:
    specs = _select_series(args.series)
    if specs is None:
        return _usage_error(
            f"--series must be 'all' or names from {sorted(ALL_SERIES)}"
        )
    if args.backfill and args.from_date is not None:
        return _usage_error("--backfill cannot be combined with --from")
    end = args.to_date or today_kst()
    if args.backfill:
        start: date | None = None
    else:
        start = args.from_date or end - timedelta(days=DEFAULT_LOOKBACK_DAYS)
        if start > end:
            return _usage_error("--from must not be after --to")
    if args.sample < 0:
        return _usage_error("--sample must be >= 0")

    write = None if args.dry_run else _session_writer()
    client = FreesisClient()
    try:
        summary = await collect(
            client=client,
            specs=specs,
            start=start,
            end=end,
            sample=args.sample,
            write=write,
        )
    finally:
        await client.aclose()
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    return EXIT_FAILURE if summary["failed"] else EXIT_OK


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.dry_run:
        # Dry-run needs no application settings, database or Sentry.
        logging.basicConfig(level=logging.INFO)
    else:
        from app.core.cli import setup_logging_and_sentry

        setup_logging_and_sentry(service_name="collect_kofia_freesis")
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
