#!/usr/bin/env python3
"""Collect KRX Open API official daily trading for one or more sessions.

Dry-run is the default and never opens a database session. ``--commit`` inserts
new rows only; existing (symbol, session_date) rows are never overwritten.
After a successful commit the stored KRX daily bars of that session are
reconciled to the official rows (hk 8568) before refreshing sector strength.
A reconciliation or refresh failure exits 1 and can be retried.
Exit codes: 0 ok, 1 fetch/parse failure, 2 missing or rejected auth key,
3 service not approved, 4 not published yet (HTTP 200 with an empty OutBlock_1;
only the newest may be empty, and an empty session writes nothing).
The key is read from ``KRX_OPENAPI_AUTH_KEY`` and is never printed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from datetime import date, timedelta
from typing import Any

from app.core.timezone import today_kst
from app.services.invest_sector_strength import refresh_sector_strength_daily
from app.services.krx_official_daily.client import KrxOpenApiClient
from app.services.krx_official_daily.collector import (
    MARKETS,
    NOT_PUBLISHED_EXIT,
    collect_official_daily,
)
from app.services.krx_official_daily.reader import received_sessions
from app.services.market_events.session_calendar import trading_sessions_in_range

logger = logging.getLogger(__name__)
KEY_ENV = "KRX_OPENAPI_AUTH_KEY"
MISSING_KEY_EXIT = 2


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Collect KRX Open API official daily trading (dry-run default)."
    )
    window = parser.add_mutually_exclusive_group(required=True)
    window.add_argument(
        "--date",
        type=date.fromisoformat,
        help="Session date (YYYY-MM-DD).",
    )
    window.add_argument(
        "--recent-sessions",
        type=int,
        choices=range(1, 11),
        metavar="N",
        help="Last 1 to 10 XKRX sessions before today in Korea.",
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
    from app.core.config import settings
    from app.services.daily_candles.repository import DailyCandlesRepository
    from app.services.daily_indicators import refresh_daily_indicators

    repository = DailyCandlesRepository(session=session)
    inserted = 0
    try:
        outcome = await repository.reconcile_kr_with_official(
            start=session_date, end=session_date
        )
        if outcome.corrected and settings.daily_indicators_refresh_enabled:
            inserted = await refresh_daily_indicators(session, "kr", session_date)
        elif outcome.corrected:
            logger.info(
                "DAILY_INDICATORS_REFRESH_ENABLED=false 설정으로 일봉 지표 갱신을 건너뜁니다."
            )
        await session.commit()
    except Exception:
        await session.rollback()
        logger.error("daily candle reconcile or indicator refresh failed")
        raise
    return {
        "corrected": outcome.corrected,
        "left_unverified": outcome.left_unverified,
        "daily_indicators_inserted": inserted,
    }


async def _recent_session(
    args: argparse.Namespace, client: KrxOpenApiClient, day: date, fetch: bool
) -> dict[str, Any]:
    if args.dry_run:
        result = await collect_official_daily(
            session_date=day, markets=args.markets, client=client
        )
        result.pop("rows", None)  # Keep the window report to counts.
        return result

    from app.core.db import AsyncSessionLocal

    async with AsyncSessionLocal() as session:
        if fetch:
            result = await collect_official_daily(
                session_date=day, markets=args.markets, client=client, session=session
            )
            if result["status"] != "ok":
                return result
        else:
            result = {"status": "ok", "exit_code": 0, "error_code": None, "inserted": 0}

        # Collection committed independently. A failed reconcile can be retried
        # even if the next run skips this date's network request.
        try:
            result["candle_reconcile"] = await _reconcile_daily_candles(session, day)
        except Exception:
            result.update(status="failed", exit_code=1, error_code="reconcile_failed")
        return result


async def _run_recent(args: argparse.Namespace, client: KrxOpenApiClient) -> int:
    today = today_kst()
    dates = trading_sessions_in_range(
        "kr", today - timedelta(days=32), today - timedelta(days=1)
    )[-args.recent_sessions :]
    sessions: list[dict[str, Any]] = []
    report: dict[str, Any] = {
        "window": dates,
        "dry_run": args.dry_run,
        "sessions": sessions,
        "error_code": None,
    }
    if not dates:
        print(json.dumps({**report, "error_code": "no_sessions", "exit_code": 1}))
        return 1

    received: set[date] = set()
    if args.commit:
        from app.core.db import AsyncSessionLocal

        async with AsyncSessionLocal() as session:
            received = await received_sessions(session, dates, args.markets)

    exit_code = 0
    refresh_needed = False
    for day in dates:
        already_received = None if args.dry_run else day in received
        fetch = day == dates[-1] or not already_received
        try:
            result = await _recent_session(args, client, day, fetch)
        except Exception:
            result = {
                "status": "failed",
                "error_code": "session_failed",
                "exit_code": 1,
            }
        if result["exit_code"] == NOT_PUBLISHED_EXIT and day != dates[-1]:
            result.update(
                status="failed", error_code="older_session_empty", exit_code=1
            )
        sessions.append(
            {
                "session_date": day,
                "already_received": already_received,
                "action": "collect" if fetch else "reconcile",
                "markets": {},
                "inserted": None,
                **result,
            }
        )
        # Even a duplicate-only collection commits market evidence before reconcile.
        collected = fetch and result.get("inserted") is not None
        corrected = result.get("candle_reconcile", {}).get("corrected", 0)
        if collected or corrected > 0:
            refresh_needed = True
        code = result["exit_code"]
        if code in (2, 3) or (code and not exit_code):
            exit_code = code
            report["error_code"] = result["error_code"]
        if code in (2, 3):
            break

    if args.commit and refresh_needed:
        try:
            await refresh_sector_strength_daily("kr")
        except Exception:
            report["sector_refresh"] = "failed"
            if exit_code not in (2, 3):
                report["error_code"] = "sector_refresh_failed"
                exit_code = 1
    report["exit_code"] = exit_code
    print(json.dumps(report, ensure_ascii=False, default=_json_default))
    return exit_code


async def run(args: argparse.Namespace) -> int:
    key = os.environ.get(KEY_ENV, "")
    if getattr(args, "recent_sessions", None) is not None:
        if not key.strip():
            print(
                json.dumps({"error_code": "missing_key", "exit_code": MISSING_KEY_EXIT})
            )
            return MISSING_KEY_EXIT
        try:
            return await _run_recent(args, KrxOpenApiClient(auth_key=key))
        except Exception:
            print(json.dumps({"error_code": "window_failed", "exit_code": 1}))
            return 1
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
