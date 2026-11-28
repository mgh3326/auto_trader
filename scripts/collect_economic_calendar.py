#!/usr/bin/env python3
"""Economic calendar collector (hk 7202).

Reads tvscreener's economic calendar (actual / forecast / previous) for one KST
date window and writes it to ``market_events`` with source ``tradingview_calendar``.
Manual lever only: nothing registers a schedule, and the DAG copy under
``deploy/dagu/at-economic-calendar/`` is not registered.

Dry-run is the default. It fetches and normalizes, prints the summary, and opens
no database session. ``--commit`` writes.

Examples:
    # Preview one day (no database)
    python -m scripts.collect_economic_calendar --from-date 2026-11-26 --to-date 2026-11-26

    # Write the default window
    python -m scripts.collect_economic_calendar --from-date 2026-11-28 \\
        --to-date 2026-12-05 --countries KR,US --commit

Exit codes: 0 ok, 1 fetch or partition failure, 2 invalid arguments.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import date
from typing import Any

from app.core.cli import setup_logging_and_sentry
from app.core.timezone import today_kst
from app.monitoring.sentry import capture_exception
from app.services.market_events.economic_calendar import (
    DEFAULT_COUNTRIES,
    MAX_WINDOW_DAYS,
    collect_economic_calendar,
    validate_window,
    write_economic_calendar,
)


def _iso_date(value: str) -> date:
    return date.fromisoformat(value)


def _countries(value: str) -> tuple[str, ...]:
    items = tuple(c.strip().upper() for c in value.split(",") if c.strip())
    if not items:
        raise argparse.ArgumentTypeError("--countries needs at least one code")
    return items


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    today = today_kst()
    parser.add_argument(
        "--from-date",
        type=_iso_date,
        default=today,
        help="first KST date (YYYY-MM-DD); default today KST",
    )
    parser.add_argument(
        "--to-date",
        type=_iso_date,
        default=None,
        help="last KST date, inclusive; default --from-date",
    )
    parser.add_argument(
        "--countries",
        type=_countries,
        default=DEFAULT_COUNTRIES,
        help="comma-separated ISO codes (default KR,US,CN,JP,EU)",
    )
    parser.add_argument(
        "--commit",
        action="store_true",
        help="write to market_events (default: dry-run, no database)",
    )
    ns = parser.parse_args(argv)
    if ns.to_date is None:
        ns.to_date = ns.from_date
    try:
        validate_window(ns.from_date, ns.to_date)
    except ValueError as exc:
        parser.error(f"{exc} (maximum {MAX_WINDOW_DAYS} days)")
    return ns


async def _collect(ns: argparse.Namespace) -> Any:
    return await collect_economic_calendar(ns.from_date, ns.to_date, ns.countries)


async def _commit(report: Any) -> Any:
    from app.core.db import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        return await write_economic_calendar(db, report)


async def run(ns: argparse.Namespace) -> dict[str, Any]:
    report = await _collect(ns)
    summary: dict[str, Any] = {
        "mode": "commit" if ns.commit else "dry-run",
        "collection": report.to_dict(),
    }
    if ns.commit:
        # A fetch error still reaches the writer, which marks the window failed.
        summary["write"] = (await _commit(report)).to_dict()
    return summary


def exit_code(summary: dict[str, Any]) -> int:
    if summary["collection"]["fetch_error"] is not None:
        return 1
    write = summary.get("write")
    if write is not None and any(p["status"] == "failed" for p in write["partitions"]):
        return 1
    return 0


async def main(argv: list[str] | None = None) -> int:
    setup_logging_and_sentry(service_name="economic-calendar-collect")
    ns = parse_args(argv)
    try:
        summary = await run(ns)
    except Exception as exc:  # operational failure outside the row-level handling
        capture_exception(exc, process="collect_economic_calendar")
        print(json.dumps({"error": type(exc).__name__}), file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True))
    return exit_code(summary)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
