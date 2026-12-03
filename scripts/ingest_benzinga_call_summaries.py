#!/usr/bin/env python3
"""Benzinga transcript-summary ingestion CLI (hk 7920).

Reads ``GET /api/v1/transcripts/summaries`` (delivery API, documented at
https://docs.benzinga.com/api-reference/delivery-api/summaries/fetch-summaries)
into ``market_events`` (``source="benzinga"``, ``category="call_summary"``)
through :class:`MarketEventsRepository` only. The trial key covers this
endpoint for all symbols (hk:doc ``report/2026-12-01/benzinga-entitlement-audit``);
the narrative stays in the bounded raw payload and only the numeric
``sentiment`` becomes a value row.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.core.cli import setup_logging_and_sentry
from app.core.db import AsyncSessionLocal
from app.monitoring.sentry import capture_exception
from app.services.benzinga_calendars.client import BenzingaCalendarClient
from app.services.benzinga_calendars.ingestion import (
    dates_in_range,
    ingest_benzinga_category_for_range,
)
from app.services.benzinga_calendars.spec import endpoint_for
from app.services.benzinga_http import (
    BenzingaApiKeyMissing,
    calendars_enabled,
    read_api_key,
)

logger = logging.getLogger(__name__)

CATEGORY = "call_summary"
EXIT_OK = 0
EXIT_FAILED = 2
GATE_OFF = 2


def _et_today() -> date:
    return datetime.now(ZoneInfo("America/New_York")).date()


def _parse_iso(value: str) -> date:
    return date.fromisoformat(value)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Ingest Benzinga transcript summaries into market_events (hk 7920)."
    )
    range_group = parser.add_mutually_exclusive_group()
    range_group.add_argument(
        "--date", type=_parse_iso, default=None, help="Single ISO date."
    )
    range_group.add_argument(
        "--from-date", type=_parse_iso, dest="from_date", default=None
    )
    parser.add_argument("--to-date", type=_parse_iso, dest="to_date", default=None)
    parser.add_argument(
        "--symbols",
        default=None,
        help="Optional single ticker as a provider-side filter "
        "(the delivery API takes one symbol; several are rejected).",
    )
    parser.add_argument(
        "--commit",
        action="store_true",
        help="Write to the database. Without it the run only previews.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "Reprocess partitions already marked succeeded. Required to capture "
            "provider revisions: without it a (category, date) partition is "
            "fetched once and never again. Same-payload re-reads still write "
            "nothing."
        ),
    )
    parser.add_argument("--max-pages", type=int, default=20, dest="max_pages")
    ns = parser.parse_args(argv)

    ns.dry_run = not ns.commit
    ns.category = CATEGORY

    if ns.date is not None:
        if ns.to_date is not None or ns.from_date is not None:
            parser.error("--date is mutually exclusive with --from-date/--to-date")
        ns.from_date = ns.date
        ns.to_date = ns.date
    elif ns.from_date is None or ns.to_date is None:
        ns.to_date = ns.to_date or _et_today()
        ns.from_date = ns.from_date or (ns.to_date - timedelta(days=6))

    if ns.from_date > ns.to_date:
        parser.error("--from-date must be <= --to-date")
    return ns


async def run(ns: argparse.Namespace) -> int:
    # The gate covers every mode: with it off the command must not open a
    # session or read a key.
    if not calendars_enabled():
        logger.error(
            "BENZINGA_CALENDARS_ENABLED is not exactly 'true'; no network call"
        )
        return GATE_OFF

    endpoint_for(CATEGORY)
    if ns.dry_run:
        summary = {
            "mode": "dry_run",
            "category": CATEGORY,
            "from_date": ns.from_date.isoformat(),
            "to_date": ns.to_date.isoformat(),
            "partitions": len(dates_in_range(ns.from_date, ns.to_date)),
            "symbols": ns.symbols,
            "force": ns.force,
        }
        print(json.dumps({"benzinga_call_summaries": summary}))
        logger.info(
            "[DRY-RUN] would ingest %s for %s..%s; pass --commit to write",
            CATEGORY,
            ns.from_date,
            ns.to_date,
            summary,
        )
        return EXIT_OK

    try:
        api_key = read_api_key()
    except BenzingaApiKeyMissing as exc:
        logger.error("%s", exc)
        return EXIT_FAILED

    client = BenzingaCalendarClient(api_key=api_key, max_pages=ns.max_pages)

    succeeded = 0
    failed = 0
    pending = 0
    per_category: dict[str, dict[str, Any]] = {}
    async with AsyncSessionLocal() as db:
        results = await ingest_benzinga_category_for_range(
            db,
            CATEGORY,
            ns.from_date,
            ns.to_date,
            symbols=ns.symbols,
            client=client,
            skip_succeeded=not ns.force,
        )
        counts = {"succeeded": 0, "failed": 0, "pending": 0, "events": 0}
        for result in results:
            counts[result.status] = counts.get(result.status, 0) + 1
            counts["events"] += result.event_count
            if result.status == "succeeded":
                succeeded += 1
            elif result.status == "pending":
                pending += 1
            else:
                failed += 1
                logger.error(
                    "ingest failed for benzinga/%s/%s: %s",
                    CATEGORY,
                    result.partition_date,
                    result.error,
                )
        per_category[CATEGORY] = counts

    summary = {
        "mode": "commit",
        "category": CATEGORY,
        "from_date": ns.from_date.isoformat(),
        "to_date": ns.to_date.isoformat(),
        "succeeded": succeeded,
        "failed": failed,
        "pending": pending,
        "per_category": per_category,
    }
    print(json.dumps({"benzinga_call_summaries": summary}))
    logger.info("benzinga call summary ingest complete: %s", summary)
    return EXIT_OK if failed == 0 else EXIT_FAILED


async def main(argv: list[str] | None = None) -> int:
    setup_logging_and_sentry(service_name="benzinga-call-summaries-ingest")
    try:
        return await run(parse_args(argv))
    except Exception:  # noqa: BLE001 - CLI boundary reports and exits nonzero
        logger.exception("benzinga call summary ingest crashed")
        capture_exception()
        return 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
