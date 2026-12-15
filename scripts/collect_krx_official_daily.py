#!/usr/bin/env python3
"""Collect KRX Open API official daily trading for one session (manual lever).

Dry-run is the default and never opens a database session. ``--commit`` inserts
new rows only; existing (symbol, session_date) rows are never overwritten.
After a successful commit the stored KRX daily bars of that session are
reconciled to the official rows (hk 8568) before refreshing sector strength.
A reconciliation or refresh failure exits 1 and can be retried.
Exit codes: 0 ok, 1 fetch/parse failure, 2 missing or rejected auth key,
3 service not approved, 4 not published yet (HTTP 200 with an empty OutBlock_1;
nothing is written and it is never read as zero trades).
The key is read from ``KRX_OPENAPI_AUTH_KEY`` and is never printed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from datetime import date
from typing import Any

from app.services.invest_sector_strength import refresh_sector_strength_daily
from app.services.krx_official_daily.client import KrxOpenApiClient
from app.services.krx_official_daily.collector import MARKETS, collect_official_daily

logger = logging.getLogger(__name__)
KEY_ENV = "KRX_OPENAPI_AUTH_KEY"
MISSING_KEY_EXIT = 2


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Collect KRX Open API official daily trading (dry-run default)."
    )
    parser.add_argument(
        "--date",
        type=date.fromisoformat,
        required=True,
        help="Session date (YYYY-MM-DD).",
    )
    parser.add_argument(
        "--market",
        choices=MARKETS,
        default=None,
        help="Limit to one market (default: both).",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch and print without database access (default).",
    )
    mode.add_argument("--commit", action="store_true", help="Insert new rows.")
    args = parser.parse_args(argv)
    args.dry_run = not args.commit
    args.markets = (args.market,) if args.market else MARKETS
    return args


def _json_default(value: Any) -> str:
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError(f"cannot serialize {type(value).__name__}")


async def _reconcile_daily_candles(session: Any, session_date: date) -> dict[str, int]:
    from app.services.daily_candles.repository import DailyCandlesRepository
    from app.services.daily_indicators import refresh_daily_indicators

    repository = DailyCandlesRepository(session=session)
    try:
        outcome = await repository.reconcile_kr_with_official(
            start=session_date, end=session_date
        )
        await session.commit()
    except Exception:
        logger.error("daily candle reconcile failed; official rows are already stored")
        raise
    inserted = 0
    if outcome.corrected:
        try:
            inserted = await refresh_daily_indicators(
                session, "kr", session_date, symbols=outcome.corrected_symbols
            )
            await session.commit()
        except Exception:
            logger.error(
                "daily indicator build failed; reconciled candles are already stored"
            )
            raise
    return {
        "corrected": outcome.corrected,
        "left_unverified": outcome.left_unverified,
        "daily_indicators_inserted": inserted,
    }


async def run(args: argparse.Namespace) -> int:
    key = os.environ.get(KEY_ENV, "")
    if not key.strip():
        logger.error("missing environment variable: %s", KEY_ENV)
        return MISSING_KEY_EXIT
    try:
        client = KrxOpenApiClient(auth_key=key)
    except ValueError:
        logger.error("missing environment variable: %s", KEY_ENV)
        return MISSING_KEY_EXIT
    try:
        if args.commit:
            from app.core.db import AsyncSessionLocal

            async with AsyncSessionLocal() as session:
                result = await collect_official_daily(
                    session_date=args.date,
                    markets=args.markets,
                    client=client,
                    session=session,
                )
                if result["status"] == "ok":
                    result["candle_reconcile"] = await _reconcile_daily_candles(
                        session, args.date
                    )
            if result["status"] == "ok":
                await refresh_sector_strength_daily("kr")
        else:
            result = await collect_official_daily(
                session_date=args.date, markets=args.markets, client=client
            )
    except Exception as exc:  # noqa: BLE001 - report the class only
        logger.error("KRX official daily collection failed: %s", type(exc).__name__)
        return 1
    print(json.dumps(result, ensure_ascii=False, default=_json_default))
    if result["status"] == "not_published_yet":
        logger.warning("KRX official daily not published yet for %s", args.date)
        return int(result["exit_code"])
    if result["status"] != "ok":
        logger.error("KRX official daily collection failed: %s", result["error_code"])
        return int(result["exit_code"])
    return 0


def main() -> int:
    args = parse_args()
    from app.core.cli import setup_logging_and_sentry

    setup_logging_and_sentry(service_name="collect_krx_official_daily")
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
