"""hk 7590: compare price-only and price + event arms over stored candidate scores.

Read-only. Reads stored scoring runs (hk 7457) and the early-detection journal
(hk 7545) inside one REPEATABLE READ READ ONLY transaction, reads next quotes
from ``quotes:toss`` (KR/US) or stored Upbit books, and writes one JSON report
file. No order of any kind, no table write, no schedule: run it by hand.

    uv run python -m scripts.candidate_arm_comparison --market kr \\
        --from 2026-11-01T00:00:00+09:00 --to 2026-12-01T00:00:00+09:00 \\
        --out /tmp/arm-comparison-kr.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from app.services.candidate_scoring import arm_comparison as ac
from app.services.candidate_scoring import arm_rules as r
from app.services.candidate_scoring.policy import MARKETS

STATEMENT_TIMEOUT_MS = 60_000
SOURCES = {
    "runs": (r.SOURCE_RUN,),
    "detections": (r.SOURCE_DETECTION,),
    "both": (r.SOURCE_RUN, r.SOURCE_DETECTION),
}


def _instant(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise argparse.ArgumentTypeError("timestamps need a UTC offset")
    return parsed


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--market", choices=MARKETS, required=True)
    parser.add_argument("--from", dest="start", type=_instant, required=True)
    parser.add_argument("--to", dest="end", type=_instant, required=True)
    parser.add_argument("--source", choices=sorted(SOURCES), default="both")
    parser.add_argument("--out", type=Path, required=True, help="report JSON path")
    parser.add_argument(
        "--limit",
        type=int,
        default=500,
        help="most runs and most detection rows read (each, default 500)",
    )
    parser.add_argument(
        "--include-trades",
        action="store_true",
        help="add per-decision and per-trade rows to the report",
    )
    args = parser.parse_args(argv)
    if args.end <= args.start:
        parser.error("--to must be after --from")
    if not 1 <= args.limit <= 5000:
        parser.error("--limit must be in [1, 5000]")
    return args


def write_report(path: Path, body: dict) -> None:
    """Write atomically: a partial report never replaces a whole one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(body, stream, ensure_ascii=False, indent=2, default=str)
            stream.write("\n")
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


async def begin_read_only(db) -> None:
    from sqlalchemy import text

    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
    await db.execute(text(f"SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}"))


async def quote_source(market: str, db):
    if market == "upbit":
        return ac.UpbitStoredBooks(db), "upbit_exec_candidate_rows", None
    if market in ("kr", "us"):
        from redis.asyncio import Redis

        from app.core.config import settings

        redis = Redis.from_url(
            settings.get_redis_url(),
            decode_responses=True,
            socket_timeout=5,
            socket_connect_timeout=5,
        )
        return ac.TossStreamQuotes(redis, market), "quotes:toss", redis
    return ac.NoQuotes(), "none", None


async def run(args: argparse.Namespace) -> dict:
    from app.core.db import AsyncSessionLocal

    as_of = datetime.now(UTC)
    sources = SOURCES[args.source]
    async with AsyncSessionLocal() as db:
        await begin_read_only(db)
        source, source_name, redis = await quote_source(args.market, db)
        try:
            stored, coverage = await ac.load_decisions(
                db, args.market, args.start, args.end, sources, args.limit
            )
            comparison = await ac.compare(
                db, stored, ac.CachedQuotes(source), as_of=as_of
            )
        finally:
            if redis is not None:
                await redis.aclose()
        await db.rollback()
    return ac.report(
        comparison,
        market=args.market,
        start=args.start,
        end=args.end,
        as_of=as_of,
        sources=sources,
        quote_source=source_name,
        include_trades=args.include_trades,
        coverage=coverage,
    )


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    body = asyncio.run(run(args))
    write_report(args.out, body)
    print(
        json.dumps(
            {
                "out": str(args.out),
                "decisions": body["decisions"],
                "groups": len(body["groups"]),
                "truncated": body["truncated"],
                "rule_sha256": body["rule_sha256"],
            }
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
