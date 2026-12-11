#!/usr/bin/env python3
"""Backfill settled daily indicators. The default previews without writing."""

from __future__ import annotations

import argparse
import asyncio
from datetime import UTC, datetime

from sqlalchemy import text


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market", required=True, choices=("kr", "us"))
    parser.add_argument("--sessions", required=True, type=int)
    parser.add_argument(
        "--symbol", action="append", help="Limit to this symbol (repeatable)."
    )
    parser.add_argument("--commit", action="store_true", help="Insert new versions.")
    args = parser.parse_args(argv)
    if args.sessions <= 0:
        parser.error("--sessions must be positive")
    return args


async def run(args: argparse.Namespace) -> None:
    from app.core.db import AsyncSessionLocal
    from app.services.daily_indicators import build_daily_indicators, settled_sessions

    now = datetime.now(UTC)
    async with AsyncSessionLocal() as db:
        for day in settled_sessions(args.market, args.sessions, now=now):
            if not args.commit:
                await db.execute(text("SET TRANSACTION READ ONLY"))
            count = await build_daily_indicators(
                db,
                args.market,
                day,
                symbols=args.symbol,
                dry_run=not args.commit,
                now=now,
            )
            if args.commit:
                await db.commit()
            else:
                await db.rollback()
            mode = "inserted" if args.commit else "would_insert"
            print(f"{args.market} {day} {mode}={count}")


def main() -> None:
    asyncio.run(run(parse_args()))


if __name__ == "__main__":
    main()
