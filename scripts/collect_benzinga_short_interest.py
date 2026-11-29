#!/usr/bin/env python3
"""US short-interest collector CLI (hk 7289).

Manual lever only — nothing registers a schedule. Dry-run is the default and
makes no network call and opens no database session; ``--commit`` is the only
flag that writes to ``market_events`` (through the Benzinga ingestion writer).

Symbols: unless ``--symbols`` is given, the active common stocks in
``us_symbol_universe`` (read only with ``--commit``) plus the ETFs we trade.
``--symbols`` replaces the common-stock list; the ETFs are still added unless
``--no-etfs``. Symbols go out in batches of ``--batch-size`` (default 50).

Examples:
    # Preview the plan for the last 200 days (no network, no database)
    python -m scripts.collect_benzinga_short_interest --symbols AAPL,MSFT

    # Write the common-stock universe plus the ETFs for the last 200 days
    python -m scripts.collect_benzinga_short_interest --commit

Gates: ``BENZINGA_CALENDARS_ENABLED`` must be exactly ``"true"`` (checked first
for every mode; off means exit 2 with no network call, no session and no key
read). ``BENZINGA_API_KEY`` is read from the environment and only its name is
ever reported. Exit codes: 0 ok, 1 a batch or partition failed or a usage
error, 2 gate off.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from app.core.cli import setup_logging_and_sentry
from app.core.config import settings
from app.core.db import AsyncSessionLocal
from app.monitoring.sentry import capture_exception
from app.services.benzinga_calendars.client import (
    DEFAULT_MAX_PAGES,
    BenzingaCalendarClient,
)
from app.services.benzinga_calendars.short_interest import (
    DEFAULT_BATCH_SIZE,
    DEFAULT_PAUSE_SECONDS,
    DEFAULT_WINDOW_DAYS,
    MAX_BATCH_SIZE,
    build_batches,
    default_window,
    load_common_stock_symbols,
    run_batches,
    select_symbols,
)
from app.services.benzinga_http import (
    BenzingaApiKeyMissing,
    calendars_enabled,
    read_api_key,
)

logger = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_FAILED = 1
GATE_OFF = 2
_ET = ZoneInfo("America/New_York")


def _parse_iso(value: str) -> date:
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected YYYY-MM-DD, got {value!r}") from exc


def _split(value: str | None) -> list[str]:
    if not value:
        return []
    return [part.strip() for part in value.split(",") if part.strip()]


def _today_et() -> date:
    return datetime.now(_ET).date()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Collect US short-interest records from Benzinga (hk 7289).",
    )
    parser.add_argument("--from-date", type=_parse_iso, default=None)
    parser.add_argument("--to-date", type=_parse_iso, default=None)
    parser.add_argument(
        "--days",
        type=int,
        default=DEFAULT_WINDOW_DAYS,
        help="window length ending today (ET) when dates are omitted "
        f"(default {DEFAULT_WINDOW_DAYS}, about twelve settlement cycles)",
    )
    parser.add_argument(
        "--symbols",
        default=None,
        help="comma-separated tickers; replaces the common-stock universe",
    )
    parser.add_argument(
        "--etfs",
        default=None,
        help="ETF tickers to add (default: SESSION_MINUTES_FIXED_SYMBOLS_US)",
    )
    parser.add_argument("--no-etfs", action="store_true")
    parser.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_BATCH_SIZE,
        help=f"symbols per request, 1..{MAX_BATCH_SIZE} (default {DEFAULT_BATCH_SIZE})",
    )
    parser.add_argument(
        "--pause-seconds",
        type=float,
        default=DEFAULT_PAUSE_SECONDS,
        help="pause between batches (default 1.0)",
    )
    parser.add_argument("--max-pages", type=int, default=DEFAULT_MAX_PAGES)
    parser.add_argument(
        "--commit",
        action="store_true",
        help="write to market_events (default is a dry run)",
    )
    return parser.parse_args(argv)


def _resolve_window(ns: argparse.Namespace) -> tuple[date, date]:
    to_date = ns.to_date or _today_et()
    if ns.from_date is not None:
        from_date = ns.from_date
    else:
        from_date, _ = default_window(to_date, ns.days)
    if from_date > to_date:
        raise ValueError("from-date must be on or before to-date")
    return from_date, to_date


async def run(ns: argparse.Namespace) -> int:
    # The gate comes first for every mode: with it off, no network call, no
    # session and no key read happen.
    if not calendars_enabled():
        logger.error(
            "BENZINGA_CALENDARS_ENABLED is not exactly 'true'; no network call"
        )
        return GATE_OFF

    try:
        from_date, to_date = _resolve_window(ns)
        if not 1 <= ns.batch_size <= MAX_BATCH_SIZE:
            raise ValueError(f"--batch-size must be between 1 and {MAX_BATCH_SIZE}")
    except ValueError as exc:
        logger.error("%s", exc)
        return EXIT_FAILED

    explicit = _split(ns.symbols) if ns.symbols is not None else None
    etfs = (
        []
        if ns.no_etfs
        else _split(ns.etfs or settings.SESSION_MINUTES_FIXED_SYMBOLS_US)
    )

    if not ns.commit:
        if explicit is not None:
            selection = select_symbols(explicit, etfs)
            batches = build_batches(selection.symbols, ns.batch_size)
            universe_note = "explicit"
        else:
            selection = None
            batches = []
            universe_note = "common_stocks_resolved_at_commit"
        summary: dict[str, Any] = {
            "mode": "dry_run",
            "from_date": from_date.isoformat(),
            "to_date": to_date.isoformat(),
            "batch_size": ns.batch_size,
            "etfs": etfs,
            "universe": universe_note,
            "symbols": list(selection.symbols) if selection else None,
            "rejected": list(selection.rejected) if selection else None,
            "batches": len(batches) if selection else None,
        }
        print(json.dumps({"benzinga_short_interest": summary}))
        logger.info(
            "[DRY-RUN] would collect short interest %s..%s; pass --commit to write",
            from_date,
            to_date,
        )
        return EXIT_OK

    try:
        api_key = read_api_key()
    except BenzingaApiKeyMissing as exc:
        logger.error("%s", exc)
        return EXIT_FAILED

    if explicit is None:
        async with AsyncSessionLocal() as db:
            base = await load_common_stock_symbols(db)
    else:
        base = explicit
    selection = select_symbols(base, etfs)
    if not selection.symbols:
        logger.error("no symbols selected; nothing to collect")
        return EXIT_FAILED
    if selection.rejected:
        logger.warning(
            "skipping %d symbol(s) that are not US database form",
            len(selection.rejected),
        )
    batches = build_batches(selection.symbols, ns.batch_size)

    client = BenzingaCalendarClient(api_key=api_key, max_pages=ns.max_pages)
    result = await run_batches(
        batches=batches,
        from_date=from_date,
        to_date=to_date,
        client=client,
        session_factory=AsyncSessionLocal,
        pause_seconds=ns.pause_seconds,
    )
    summary = {
        "mode": "commit",
        "from_date": from_date.isoformat(),
        "to_date": to_date.isoformat(),
        "symbols": len(selection.symbols),
        "rejected": len(selection.rejected),
        **result.as_dict(),
    }
    print(json.dumps({"benzinga_short_interest": summary}))
    logger.info("benzinga short-interest collection complete: %s", summary)
    if result.failed_batches:
        for index in result.failed_batches:
            logger.error("short-interest batch %d failed; rerun after reviewing", index)
        return EXIT_FAILED
    return EXIT_OK


async def main(argv: list[str] | None = None) -> int:
    setup_logging_and_sentry(service_name="benzinga-short-interest")
    ns = parse_args(argv)
    try:
        return await run(ns)
    except Exception as exc:
        capture_exception(exc, process="collect_benzinga_short_interest")
        logger.error("collect_benzinga_short_interest crashed: %s", exc, exc_info=True)
        return EXIT_FAILED


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))


__all__ = ["main", "parse_args", "run"]
