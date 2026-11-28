#!/usr/bin/env python3
"""Benzinga NewsQuantified ingestion CLI (hk 7188).

Manual lever only — nothing registers a schedule. Dry-run is the default and
makes no network call; ``--commit`` reads the endpoint and writes
``market_events`` rows (``source=benzinga``, ``category=news_reaction``).

Examples:
    # Preview the windows of a run (no network, no writes)
    python -m scripts.ingest_benzinga_news_quantified \\
        --from-date 2026-11-24 --to-date 2026-11-27

    # Today (US/Eastern), every symbol the provider returns
    python -m scripts.ingest_benzinga_news_quantified --commit

    # A symbol list for one day
    python -m scripts.ingest_benzinga_news_quantified \\
        --date 2026-11-27 --symbols NVDA,AMD --commit

    # Walk back as far as the plan serves data, at most 365 days
    python -m scripts.ingest_benzinga_news_quantified \\
        --backfill-days 365 --commit

Without ``--symbols`` the query carries no symbol filter (the documented
parameter is optional).

Gates: ``BENZINGA_CALENDARS_ENABLED`` must be exactly ``"true"`` (checked
before any network, database or key read; exit 2) and ``BENZINGA_API_KEY`` must
hold the key. A missing key reports the env variable name only.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from app.core.cli import setup_logging_and_sentry
from app.core.db import AsyncSessionLocal
from app.core.symbol import to_db_symbol
from app.monitoring.sentry import capture_exception
from app.services.benzinga_http import (
    BenzingaApiKeyMissing,
    calendars_enabled,
    read_api_key,
    redact_token,
)
from app.services.benzinga_news_quantified.client import (
    DEFAULT_MAX_PAGES,
    BenzingaNewsQuantifiedClient,
)
from app.services.benzinga_news_quantified.ingestion import (
    STATUS_FAILED,
    WindowResult,
    backfill_news_reaction,
    backfill_windows,
    daily_windows,
    ingest_news_reaction_window,
)
from app.services.benzinga_news_quantified.normalizer import ZONE_BASIS_OBSERVED

logger = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_FAILED = 2
GATE_OFF = 2
EXIT_CRASHED = 1
SUMMARY_KEY = "benzinga_news_reaction"

_SYMBOL_RE = re.compile(r"[A-Z][A-Z0-9]{0,9}(?:\.[A-Z0-9]{1,4})?")


def today_eastern() -> date:
    return datetime.now(ZoneInfo("America/New_York")).date()


def _parse_symbols(value: str) -> tuple[str, ...]:
    symbols: dict[str, None] = {}
    for token in value.split(","):
        if not token.strip():
            continue
        symbol = to_db_symbol(token.strip()).upper()
        if _SYMBOL_RE.fullmatch(symbol) is None:
            raise argparse.ArgumentTypeError(f"not a US ticker: {token.strip()!r}")
        symbols[symbol] = None
    if not symbols:
        # An empty list must not silently widen to the unfiltered query.
        raise argparse.ArgumentTypeError("--symbols holds no ticker")
    return tuple(symbols)


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return number


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Ingest Benzinga NewsQuantified into market_events (hk 7188)."
    )
    start_group = parser.add_mutually_exclusive_group()
    start_group.add_argument(
        "--date", type=date.fromisoformat, default=None, help="Single ISO date."
    )
    start_group.add_argument(
        "--from-date", type=date.fromisoformat, dest="from_date", default=None
    )
    start_group.add_argument(
        "--backfill-days",
        type=_positive_int,
        dest="backfill_days",
        default=None,
        help=(
            "Walk back this many days (ending at --to-date, default US/Eastern "
            "today) in weekly windows. Without --symbols it stops at the first "
            "older window with no rows."
        ),
    )
    parser.add_argument(
        "--to-date", type=date.fromisoformat, dest="to_date", default=None
    )
    parser.add_argument(
        "--symbols",
        type=_parse_symbols,
        default=(),
        help="Comma-separated tickers; omit for the unfiltered query.",
    )
    parser.add_argument(
        "--commit",
        action="store_true",
        help="Read the endpoint and write to the database.",
    )
    parser.add_argument(
        "--max-pages",
        type=_positive_int,
        default=DEFAULT_MAX_PAGES,
        dest="max_pages",
        help="Pages per window; reaching it with data left fails the window.",
    )
    ns = parser.parse_args(argv)
    ns.dry_run = not ns.commit

    if ns.date is not None:
        if ns.to_date is not None:
            parser.error("--date is mutually exclusive with --to-date")
        ns.from_date = ns.to_date = ns.date
    elif ns.backfill_days is not None:
        ns.to_date = ns.to_date or today_eastern()
    else:
        today = today_eastern()
        if ns.from_date is None:
            ns.from_date = ns.to_date or today
        ns.to_date = ns.to_date or max(today, ns.from_date)
    if ns.from_date is not None and ns.from_date > ns.to_date:
        parser.error("--from-date must be <= --to-date")
    return ns


def _windows(ns: argparse.Namespace) -> list[tuple[date, date]]:
    if ns.backfill_days is not None:
        return backfill_windows(ns.to_date, ns.backfill_days)
    return daily_windows(ns.from_date, ns.to_date)


def _plan(ns: argparse.Namespace) -> dict[str, Any]:
    windows = _windows(ns)
    return {
        "mode": "dry_run" if ns.dry_run else "commit",
        "from_date": min(start for start, _ in windows).isoformat(),
        "to_date": ns.to_date.isoformat(),
        "backfill_days": ns.backfill_days,
        "windows_planned": len(windows),
        "symbols": list(ns.symbols) or None,
    }


def _timezone_summary(results: list[WindowResult]) -> dict[str, Any]:
    """The run's session check by Eastern offset, e.g. the EDT confirmation."""
    regimes = sorted({regime for r in results for regime in r.main_rows})
    return {
        "basis": ZONE_BASIS_OBSERVED,
        "pages": sum(r.pages for r in results),
        "pages_untrusted": sum(r.pages_timezone_untrusted for r in results),
        "main_rows": {
            regime: {
                "checked": sum(r.main_rows.get(regime, 0) for r in results),
                "outside_session": sum(
                    r.main_rows_outside_session.get(regime, 0) for r in results
                ),
            }
            for regime in regimes
        },
    }


def _totals(results: list[WindowResult]) -> dict[str, int]:
    keys = (
        "rows_fetched",
        "rows_usable",
        "written",
        "unchanged",
        "stale_skipped",
        "out_of_scope",
        "duplicates",
        "duplicate_conflicts",
        "outside_window",
    )
    totals = {key: sum(getattr(r, key) for r in results) for key in keys}
    totals["rejected"] = sum(sum(r.rejected.values()) for r in results)
    totals["windows_failed"] = sum(r.status == STATUS_FAILED for r in results)
    return totals


async def run(ns: argparse.Namespace) -> int:
    # The gate comes first: with it off there is no key read, session or socket.
    if not calendars_enabled():
        logger.error(
            "BENZINGA_CALENDARS_ENABLED is not exactly 'true'; no network call"
        )
        return GATE_OFF

    if ns.dry_run:
        print(json.dumps({SUMMARY_KEY: _plan(ns)}))
        logger.info("[DRY-RUN] pass --commit to read the endpoint and write")
        return EXIT_OK

    try:
        api_key = read_api_key()
    except BenzingaApiKeyMissing as exc:
        logger.error("%s", exc)
        return EXIT_FAILED

    client = BenzingaNewsQuantifiedClient(api_key=api_key, max_pages=ns.max_pages)
    summary = _plan(ns)
    async with AsyncSessionLocal() as db:
        if ns.backfill_days is not None:
            backfill = await backfill_news_reaction(
                db, ns.to_date, ns.backfill_days, client=client, symbols=ns.symbols
            )
            results = backfill.windows
            oldest = backfill.oldest_date_with_data
            summary["backfill"] = {
                "stopped_reason": backfill.stopped_reason,
                "oldest_date_queried": backfill.oldest_date_queried.isoformat(),
                "oldest_date_reached": oldest.isoformat() if oldest else None,
            }
        else:
            results = [
                await ingest_news_reaction_window(
                    db, start, end, client=client, symbols=ns.symbols
                )
                for start, end in _windows(ns)
            ]

    summary["totals"] = _totals(results)
    summary["timezone_check"] = _timezone_summary(results)
    summary["windows"] = [result.summary() for result in results]
    print(json.dumps({SUMMARY_KEY: summary}))
    failed = [r for r in results if r.status == STATUS_FAILED]
    for result in failed:
        logger.error(
            "window %s..%s failed: %s", result.from_date, result.to_date, result.error
        )
    return EXIT_FAILED if failed else EXIT_OK


async def main(argv: list[str] | None = None) -> int:
    setup_logging_and_sentry(service_name="benzinga-news-quantified-ingest")
    ns = parse_args(argv)
    try:
        return await run(ns)
    except Exception as exc:
        capture_exception(exc, process="ingest_benzinga_news_quantified")
        # No traceback text here: an unforeseen message must pass redaction.
        logger.error(
            "ingest_benzinga_news_quantified crashed: %s: %s",
            type(exc).__name__,
            redact_token(str(exc)),
        )
        return EXIT_CRASHED


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
