#!/usr/bin/env python3
"""Collect KR short-selling, securities-lending and credit daily rows from Toss (hk 7288).

Manual lever. Dry-run is the default and needs ``--symbols`` (it never opens a database
session); ``--commit`` reads the active common-stock universe when ``--symbols`` is
omitted and writes through ``app.services.kr_short_credit.store`` only.

Exit codes: 0 all symbols ok, 1 any failure, truncation or write failure, 2 bad input.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from typing import Any

from app.core.symbol import KR_SHORT_CODE
from app.services.kr_short_credit.collector import collect
from app.services.kr_short_credit.fetch import PAGE_COUNT, RequestPacer
from app.services.kr_short_credit.rows import SymbolRows

logger = logging.getLogger(__name__)
EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Collect KR short-selling, lending and credit daily rows from Toss."
    )
    parser.add_argument(
        "--symbols",
        default=None,
        help="Comma-separated 6-character KR codes. Required for dry-run.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Cap the universe size (with --commit and no --symbols).",
    )
    parser.add_argument(
        "--count",
        type=int,
        default=20,
        help="Rows per provider page, 1..100 (default 20).",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=1,
        help="Pages per endpoint. 1 = latest page only; >1 = backfill, "
        "and a symbol that hits the cap is reported as truncated.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run", action="store_true", help="Fetch and report, no writes (default)."
    )
    mode.add_argument("--commit", action="store_true", help="Insert fetched rows.")
    args = parser.parse_args(argv)
    args.dry_run = not args.commit
    return args


def _usage_error(message: str) -> int:
    print(json.dumps({"error": message}, ensure_ascii=False))
    return EXIT_USAGE


def _explicit_symbols(raw: str) -> list[str] | None:
    items = [item.strip() for item in raw.split(",") if item.strip()]
    if not items or any(KR_SHORT_CODE.fullmatch(item) is None for item in items):
        return None
    return sorted(set(items))


async def run(args: argparse.Namespace) -> int:
    if not 1 <= args.count <= PAGE_COUNT:
        return _usage_error(f"--count must be 1..{PAGE_COUNT}")
    if args.max_pages < 1:
        return _usage_error("--max-pages must be >= 1")
    explicit: list[str] | None = None
    if args.symbols is not None:
        explicit = _explicit_symbols(args.symbols)
        if explicit is None:
            return _usage_error("--symbols must be 6-character KR codes")
    if args.dry_run and explicit is None:
        return _usage_error(
            "dry-run needs --symbols; the universe is read only with --commit"
        )

    from app.services.kr_short_credit.view import build_read_view

    try:
        view = build_read_view()
    except Exception as exc:
        logger.error("Toss read client unavailable: %s", type(exc).__name__)
        return EXIT_FAILURE

    try:
        write = None
        if explicit is not None:
            symbols = explicit
        else:
            from app.core.db import AsyncSessionLocal
            from app.services.kr_short_credit.universe import (
                load_active_common_stock_symbols,
            )

            async with AsyncSessionLocal() as session:
                symbols = await load_active_common_stock_symbols(session)
        if args.limit is not None:
            symbols = symbols[: max(args.limit, 0)]
        if not args.dry_run:
            write = _session_writer()
        summary = await collect(
            view=view,
            symbols=symbols,
            pacer=RequestPacer(),
            count=args.count,
            max_pages=args.max_pages,
            write=write,
        )
        summary["mode"] = "dry-run" if args.dry_run else "commit"
        print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
        clean = not summary["failures"] and not summary["truncated"]
        return EXIT_OK if clean else EXIT_FAILURE
    finally:
        await view.aclose()


def _session_writer() -> Any:
    from app.core.db import AsyncSessionLocal
    from app.services.kr_short_credit.store import insert_symbol_rows

    async def write(rows: SymbolRows) -> dict[str, int]:
        async with AsyncSessionLocal() as session:
            try:
                counts = await insert_symbol_rows(session, rows)
                await session.commit()
            except Exception:
                await session.rollback()
                raise
        return counts

    return write


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    from app.core.cli import setup_logging_and_sentry

    setup_logging_and_sentry(service_name="collect_kr_short_credit_daily")
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
