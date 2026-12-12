#!/usr/bin/env python3
"""Backfill settled daily indicators in bounded batches; preview is the default."""

from __future__ import annotations

import argparse
import asyncio
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import text


DEFAULT_BATCH_SIZE = 100
DEFAULT_PAUSE_SECONDS = 1.0
DEFAULT_MAX_ROWS = 100


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market", required=True, choices=("kr", "us"))
    parser.add_argument("--sessions", required=True, type=int)
    parser.add_argument(
        "--symbol", action="append", help="Limit to this symbol (repeatable)."
    )
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)
    parser.add_argument("--pause-seconds", type=float, default=DEFAULT_PAUSE_SECONDS)
    parser.add_argument(
        "--max-rows",
        type=int,
        default=DEFAULT_MAX_ROWS,
        help="Maximum rows per INSERT statement.",
    )
    parser.add_argument("--commit", action="store_true", help="Insert new versions.")
    args = parser.parse_args(argv)
    if args.sessions <= 0:
        parser.error("--sessions must be positive")
    if args.batch_size <= 0 or args.max_rows <= 0 or args.pause_seconds < 0:
        parser.error(
            "batch size and max rows must be positive; pause cannot be negative"
        )
    return args


def batches(items: list[str], size: int):
    for start in range(0, len(items), size):
        yield items[start : start + size]


async def pause_between_batches(index: int, total: int, seconds: float) -> None:
    if index + 1 < total and seconds:
        await asyncio.sleep(seconds)


async def session_symbols(
    db, market: str, day, explicit: list[str] | None
) -> list[str]:
    if explicit is not None:
        return sorted({symbol.strip().upper() for symbol in explicit if symbol.strip()})
    table, partition, zone = (
        ("kr_candles_1d", "venue", "Asia/Seoul")
        if market == "kr"
        else ("us_candles_1d", "exchange", "UTC")
    )
    start = datetime.combine(day, time.min, UTC if zone == "UTC" else ZoneInfo(zone))
    end = start + timedelta(days=1)
    result = await db.execute(
        text(f"""
        SELECT DISTINCT symbol FROM public.{table}
        WHERE time >= :start AND time < :end
        ORDER BY symbol
    """),
        {"start": start, "end": end},
    )
    return [row[0] for row in result]


async def run(args: argparse.Namespace) -> None:
    from app.core.db import AsyncSessionLocal
    from app.services.daily_indicators import build_daily_indicators, settled_sessions

    now = datetime.now(UTC)
    async with AsyncSessionLocal() as db:
        for day in settled_sessions(args.market, args.sessions, now=now):
            symbols = await session_symbols(db, args.market, day, args.symbol)
            if not args.commit:
                # Symbol discovery itself starts a transaction; finish it so
                # each batch can set READ ONLY before its first statement.
                await db.rollback()
            for index, group in enumerate(batches(symbols, args.batch_size)):
                if not args.commit:
                    await db.execute(text("SET TRANSACTION READ ONLY"))
                count = await build_daily_indicators(
                    db,
                    args.market,
                    day,
                    symbols=group,
                    dry_run=not args.commit,
                    now=now,
                    max_rows_per_statement=args.max_rows,
                )
                if args.commit:
                    await db.commit()
                else:
                    await db.rollback()
                mode = "inserted" if args.commit else "would_insert"
                print(f"{args.market} {day} symbols={len(group)} {mode}={count}")
                total = (len(symbols) + args.batch_size - 1) // args.batch_size
                await pause_between_batches(index, total, args.pause_seconds)


def main() -> None:
    asyncio.run(run(parse_args()))


if __name__ == "__main__":
    main()
