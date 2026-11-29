#!/usr/bin/env python3
"""Collect USD-M demo income evidence into ``review.binance_usdm_income`` (hk 7369).

Manual lever, scheduleless. Every run — dry-run included — requires
``--confirm-demo`` plus ``BINANCE_TREND_DEMO_ENABLED`` and
``BINANCE_FUTURES_DEMO_ENABLED`` exactly ``"true"``, the same triple gate as
the other ``binance_trend*`` levers, because the run reads the trend state
tables and signs requests against the demo account.

Dry-run is the default: it fetches ``GET /fapi/v1/income`` on
``demo-fapi.binance.com`` (signed GETs only), attributes each
``FUNDING_FEE`` / ``COMMISSION`` / ``REALIZED_PNL`` row to the TREND-TSMOM
holding windows (SELECT only) and prints the report — nothing is written.
``--commit`` inserts through ``app.services.brokers.binance.usdm_income.store``
only; ``(income_type, tran_id)`` dedupe makes reruns idempotent.

Exit codes: 0 clean, 1 fetch/write/truncation failure, 2 bad input or env.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import sys
from typing import Any

from app.core.db import AsyncSessionLocal
from app.services.brokers.binance.futures_demo.errors import (
    BinanceFuturesDemoDisabled,
    BinanceFuturesDemoMissingCredentials,
)
from app.services.brokers.binance.trend.executor import TrendDemoClient
from app.services.brokers.binance.trend.state import TrendStateService
from app.services.brokers.binance.usdm_income import (
    HoldingWindow,
    collect_income,
    insert_income_rows,
)

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2


def _usage_error(message: str) -> int:
    print(json.dumps({"error": message}, ensure_ascii=False))
    return EXIT_USAGE


def _parse_time_ms(raw: str | None, *, flag: str) -> int | None:
    if raw is None:
        return None
    try:
        value = dt.datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"{flag} must be an ISO-8601 timestamp") from None
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{flag} must carry a timezone offset")
    return int(value.timestamp() * 1000)


def _guard(args: argparse.Namespace) -> None:
    if not args.confirm_demo:
        raise SystemExit("binance_trend_income requires --confirm-demo for every run")
    if os.environ.get("BINANCE_TREND_DEMO_ENABLED") != "true":
        raise SystemExit("BINANCE_TREND_DEMO_ENABLED must be true")
    if os.environ.get("BINANCE_FUTURES_DEMO_ENABLED") != "true":
        raise SystemExit("BINANCE_FUTURES_DEMO_ENABLED must be true")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Collect USD-M demo income evidence (dry-run default)."
    )
    parser.add_argument(
        "--confirm-demo",
        action="store_true",
        help="Required on every run (reads trend state, signs demo requests).",
    )
    parser.add_argument(
        "--from-time",
        default=None,
        help="ISO-8601 start (inclusive). Default: earliest held window entry.",
    )
    parser.add_argument(
        "--to-time",
        default=None,
        help="ISO-8601 end (inclusive). Default: now (UTC).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=1000,
        help="Rows per provider page, 1..1000 (default 1000).",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=1000,
        help="Page cap per run (default 1000); hitting it reports truncated.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run", action="store_true", help="Fetch and report, no writes (default)."
    )
    mode.add_argument("--commit", action="store_true", help="Insert fetched rows.")
    args = parser.parse_args(argv)
    args.dry_run = not args.commit
    return args


def _to_window(snapshot: Any) -> HoldingWindow:
    return HoldingWindow(
        signal_key=snapshot.signal_key,
        symbol=snapshot.symbol,
        side=snapshot.side,
        entered_at=snapshot.entered_at,
        exit_at=snapshot.exit_at,
    )


def _dt_to_ms(value: dt.datetime) -> int:
    return int(value.timestamp() * 1000)


def _session_writer() -> Any:
    async def write(rows: Any) -> int:
        async with AsyncSessionLocal() as session:
            try:
                inserted = await insert_income_rows(session, rows)
                await session.commit()
            except Exception:
                await session.rollback()
                raise
        return inserted

    return write


async def _run(args: argparse.Namespace) -> int:
    _guard(args)
    if not 1 <= args.limit <= 1000:
        return _usage_error("--limit must be 1..1000")
    if args.max_pages < 1:
        return _usage_error("--max-pages must be >= 1")
    try:
        from_ms = _parse_time_ms(args.from_time, flag="--from-time")
        to_ms = _parse_time_ms(args.to_time, flag="--to-time")
    except ValueError as exc:
        return _usage_error(str(exc))

    try:
        # TrendDemoClient.from_env re-checks the exact HTTPS demo origin —
        # the generic futures client validates the hostname only, which would
        # let an http:// base URL carry the API key and signature in cleartext.
        client = TrendDemoClient.from_env()
    except (
        BinanceFuturesDemoDisabled,
        BinanceFuturesDemoMissingCredentials,
        ValueError,
    ) as exc:
        return _usage_error(f"demo client unavailable: {type(exc).__name__}")

    state = TrendStateService(AsyncSessionLocal)
    try:
        snapshots = await state.list_held_signal_windows()
    except Exception as exc:
        await client.aclose()
        print(json.dumps({"error": f"window read failed: {type(exc).__name__}"}))
        return EXIT_FAILURE
    windows = [_to_window(snapshot) for snapshot in snapshots]

    if from_ms is None:
        entries = [s.entered_at for s in snapshots if s.entered_at is not None]
        if not entries:
            await client.aclose()
            return _usage_error("no held signal windows; pass --from-time explicitly")
        from_ms = _dt_to_ms(min(entries))
    if to_ms is None:
        to_ms = _dt_to_ms(dt.datetime.now(dt.UTC))
    if from_ms > to_ms:
        await client.aclose()
        return _usage_error("--from-time must not be after --to-time")

    writer = None if args.dry_run else _session_writer()
    received_at = dt.datetime.now(dt.UTC)
    try:
        report = await collect_income(
            client=client,
            windows=windows,
            from_ms=from_ms,
            to_ms=to_ms,
            received_at=received_at,
            limit=args.limit,
            max_pages=args.max_pages,
            writer=writer,
        )
    except Exception as exc:
        print(json.dumps({"error": f"collect failed: {type(exc).__name__}"}))
        return EXIT_FAILURE
    finally:
        await client.aclose()

    payload = {
        "event": "binance_trend_income",
        "mode": "commit" if args.commit else "dry_run",
        **report.to_json_dict(),
    }
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True), flush=True)
    return EXIT_OK if not report.truncated else EXIT_FAILURE


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    from app.core.cli import setup_logging_and_sentry

    setup_logging_and_sentry(service_name="binance_trend_income")
    return asyncio.run(_run(args))


if __name__ == "__main__":
    sys.exit(main())
