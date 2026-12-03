#!/usr/bin/env python3
"""Collect Naver KR program-trading flows for one bizdate (manual; dry-run default).

Examples:
  uv run python -m scripts.collect_kr_program_trading --bizdate 2026-12-01
  uv run python -m scripts.collect_kr_program_trading --bizdate 2026-12-01 --period TIME --commit
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import uuid
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from app.services.kr_program_trading.client import (
    ALLOWED_MARKETS,
    ALLOWED_TRADE_TYPES,
    NaverProgramClient,
)
from app.services.kr_program_trading.collector import (
    DEFAULT_MAX_PAGES,
    PERIODS,
    collect_bizdate,
    exit_code,
    writable_observations,
)

logger = logging.getLogger(__name__)
KST = ZoneInfo("Asia/Seoul")


def _today_kst() -> date:
    return datetime.now(KST).date()


def _csv(value: str, allowed: tuple[str, ...] | frozenset[str]) -> tuple[str, ...]:
    items = tuple(part.strip().upper() for part in value.split(",") if part.strip())
    if not items or any(item not in allowed for item in items):
        raise argparse.ArgumentTypeError(f"expected a subset of {sorted(allowed)}")
    return items


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Collect Naver KR program-trading flows (arbitrage / non-arbitrage / total)."
    )
    parser.add_argument(
        "--bizdate",
        type=date.fromisoformat,
        default=None,
        help="Trading date (YYYY-MM-DD); defaults to today in KST.",
    )
    parser.add_argument(
        "--market",
        type=lambda v: _csv(v, ALLOWED_MARKETS),
        default=tuple(sorted(ALLOWED_MARKETS)),
        help="KOSPI, KOSDAQ or both (comma-separated).",
    )
    parser.add_argument(
        "--venue",
        type=lambda v: _csv(v, ALLOWED_TRADE_TYPES),
        default=tuple(sorted(ALLOWED_TRADE_TYPES)),
        help="KRX, NXT or both (comma-separated).",
    )
    parser.add_argument(
        "--period",
        type=lambda v: _csv(v, PERIODS),
        default=PERIODS,
        help="DATE (daily, revised later), TIME (intraday, provisional) or both.",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=DEFAULT_MAX_PAGES,
        help="Upper bound on 30-row pages per target.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run", action="store_true", help="Fetch and print only (default)."
    )
    mode.add_argument(
        "--commit", action="store_true", help="Append new revisions to the database."
    )
    args = parser.parse_args(argv)
    if not 1 <= args.max_pages <= 200:
        parser.error("--max-pages must be between 1 and 200")
    args.bizdate_value = args.bizdate or _today_kst()
    args.dry_run = not args.commit
    return args


def _json_default(value: Any) -> str:
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError(f"cannot serialize {type(value).__name__}")


async def run(args: argparse.Namespace) -> int:
    client = NaverProgramClient()
    results = await collect_bizdate(
        client,
        bizdate=args.bizdate_value,
        markets=args.market,
        venues=args.venue,
        periods=args.period,
        max_pages=args.max_pages,
    )
    report: dict[str, Any] = {
        "bizdate": args.bizdate_value,
        "dry_run": args.dry_run,
        "targets": [result.summary() for result in results],
    }
    observations = writable_observations(results)
    if args.dry_run:
        report["would_write"] = len(observations)
    else:
        from app.core.db import AsyncSessionLocal
        from app.services.kr_program_trading.store import insert_observations

        batch_id = f"kr-program-{uuid.uuid4()}"
        async with AsyncSessionLocal() as session:
            counts = await insert_observations(session, observations, batch_id=batch_id)
            await session.commit()
        report["batch_id"] = batch_id
        report["written"] = counts
    print(json.dumps(report, ensure_ascii=False, default=_json_default))
    return exit_code(results)


def main() -> int:
    args = parse_args()
    from app.core.cli import setup_logging_and_sentry

    setup_logging_and_sentry(service_name="collect_kr_program_trading")
    try:
        return asyncio.run(run(args))
    except Exception as exc:
        logger.error("KR program-trading collection failed: %s", type(exc).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
