"""Collect Binance USD-M daily bars for candidate scoring (hk 7584).

Manual only. The default is a dry run: it fetches closed daily bars from the
Futures Demo public data host and prints what would be stored, without
touching the database. ``--commit`` writes the bars through the daily-candle
repository. There is no scheduler registration.

Exit codes: 0 every selected symbol fetched, 1 at least one symbol failed,
2 usage error.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime
from typing import Any


def _parse_symbols(raw: str | None) -> list[str] | None:
    if raw is None:
        return None
    symbols = [item.strip().upper() for item in raw.split(",") if item.strip()]
    if not symbols:
        raise argparse.ArgumentTypeError("--symbols needs at least one symbol")
    return symbols


def _summary(result: dict[str, Any]) -> dict[str, Any]:
    per_symbol = {
        symbol: {
            "bars": len(bars),
            "first": bars[0].open_time.date().isoformat() if bars else None,
            "last": bars[-1].open_time.date().isoformat() if bars else None,
        }
        for symbol, bars in sorted(result["bars"].items())
    }
    return {
        "discovered_tradable_usdt_perpetuals": result["discovered"],
        "selected": len(result["selected"]),
        "symbols": per_symbol,
        "errors": dict(sorted(result["errors"].items())),
        "fetch_started_at": result["fetch_started_at"].isoformat(),
    }


async def _run(args: argparse.Namespace) -> dict[str, Any]:
    from app.services.brokers.binance.usdm_daily_klines import collect_usdm_daily
    from app.services.candidate_scoring.usdm_daily import store_usdm_daily

    now = datetime.now(UTC)
    result = await collect_usdm_daily(
        max_symbols=args.max_symbols,
        limit=args.limit,
        now=now,
        symbols=args.symbols,
    )
    report: dict[str, Any] = {
        "mode": "commit" if args.commit else "dry_run",
        "collected_at": now.isoformat(),
        **_summary(result),
    }
    if args.commit:
        from app.core.db import AsyncSessionLocal

        async with AsyncSessionLocal() as db:
            written = await store_usdm_daily(
                db, result["bars"], fetch_started_at=result["fetch_started_at"]
            )
            await db.commit()
        report["bars_submitted"] = written
    else:
        report["bars_submitted"] = None
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--symbols",
        type=_parse_symbols,
        default=None,
        help="comma-separated USDT perpetuals; default is the largest by 24h volume",
    )
    parser.add_argument("--max-symbols", type=int, default=200)
    parser.add_argument(
        "--limit", type=int, default=100, help="daily bars per symbol (1..100)"
    )
    parser.add_argument(
        "--commit", action="store_true", help="write the bars (default: dry run)"
    )
    args = parser.parse_args(argv)
    if args.max_symbols <= 0:
        parser.error("--max-symbols must be positive")
    if not 1 <= args.limit <= 100:
        parser.error("--limit must be in [1, 100]")
    try:
        report = asyncio.run(_run(args))
    except ValueError as exc:
        print(json.dumps({"error": type(exc).__name__, "detail": str(exc)}))
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
