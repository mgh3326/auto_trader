#!/usr/bin/env python3
"""Keep ``kr_krx_short_balance_daily`` at the newest 252 trade dates (hk 8657).

Manual lever. Dry-run is the default and only SELECTs: it prints the oldest kept trade
date, how many dates and rows are older and would go. ``--commit`` deletes them in
autocommit batches of whole trade dates, switching the table's insert-only row guard off
and on inside each batch (one statement, so a failure leaves the guard enabled).

Run it with a DSN whose role owns the table (the migration owner); ``at_app`` cannot
delete. The DSN is read from the environment variable named by ``--database-url-env``
(default ``DATABASE_URL``); its value is never printed. Only counts and dates are printed.
Not scheduled by the repository: ``deploy/dagu/at-krx-short-balance-retention/`` is an
unregistered copy.

Exit codes: 0 finished (also when nothing is older), 1 database or shape error, 2 usage.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

from sqlalchemy.ext.asyncio import create_async_engine

from app.services.krx_short_balance import retention

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Report only (default).")
    mode.add_argument("--commit", action="store_true", help="Delete the old dates.")
    parser.add_argument(
        "--keep-sessions",
        type=int,
        default=retention.KEEP_SESSIONS,
        help=f"Newest distinct trade dates to keep (default {retention.KEEP_SESSIONS}).",
    )
    parser.add_argument(
        "--batch-dates",
        type=int,
        default=retention.DEFAULT_BATCH_DATES,
        help="Trade dates deleted per batch.",
    )
    parser.add_argument(
        "--database-url-env",
        default="DATABASE_URL",
        help="Name of the environment variable holding an owner DSN.",
    )
    args = parser.parse_args(argv)
    args.dry_run = not args.commit
    return args


def _summary(chosen: retention.RetentionPlan, args: argparse.Namespace) -> dict:
    return {
        "mode": "dry-run" if args.dry_run else "commit",
        "keep_sessions": chosen.keep_sessions,
        "oldest_kept_trade_date": chosen.cutoff.isoformat() if chosen.cutoff else None,
        "dates_selected": chosen.dates,
        "rows_selected": chosen.rows,
    }


async def _run(args: argparse.Namespace, url: str) -> dict:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as probe:
            chosen = await retention.plan(probe, keep_sessions=args.keep_sessions)
        summary = _summary(chosen, args)
        if not args.dry_run and chosen.selected:
            async with engine.connect() as conn:
                conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
                summary["dates_deleted"] = await retention.prune(
                    conn, chosen, batch_dates=args.batch_dates
                )
        return summary
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.keep_sessions < 1 or args.batch_dates < 1:
        print(json.dumps({"error": "--keep-sessions and --batch-dates must be >= 1"}))
        return EXIT_USAGE
    url = os.environ.get(args.database_url_env, "")
    if not url:
        print(json.dumps({"error": f"{args.database_url_env} is not set"}))
        return EXIT_USAGE
    try:
        summary = asyncio.run(_run(args, url))
    except Exception as exc:  # noqa: BLE001 - report the class only, never the DSN
        print(json.dumps({"error": type(exc).__name__}))
        return EXIT_ERROR
    print(json.dumps(summary))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
