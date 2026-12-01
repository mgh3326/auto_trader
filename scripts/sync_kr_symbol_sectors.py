#!/usr/bin/env python3
"""Fill KR symbol sectors from Naver industry membership (dry-run by default)."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from typing import Any

from app.services.kr_symbol_sectors import KRSectorFetchError, NaverKRSectorClient

logger = logging.getLogger(__name__)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Synchronize KR symbol sectors from Naver industry membership."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch and report without opening a database session (default).",
    )
    mode.add_argument("--commit", action="store_true", help="Write sector assignments.")
    args = parser.parse_args(argv)
    args.dry_run = not args.commit
    return args


async def run(args: argparse.Namespace) -> int:
    try:
        industries, members = await NaverKRSectorClient().fetch_sector_map()
    except KRSectorFetchError as exc:
        logger.error("KR sector source failed: %s", str(exc))
        print(json.dumps({"error": "naver_read_failed"}, ensure_ascii=False))
        return 1

    if args.dry_run:
        summary: dict[str, Any] = {
            "mode": "dry-run",
            "industries": len(industries),
            "members": len(members),
            "mapped_members": None,
            "active_kr_universe": None,
            "coverage_pct": None,
            "outside_universe": None,
            "changed_assignments": None,
            "unmapped_active_symbols": None,
            "database": "not_opened",
        }
    else:
        from app.core.db import AsyncSessionLocal
        from app.services.kr_symbol_sectors_sync import (
            apply_kr_symbol_sectors_sync,
            plan_kr_symbol_sectors_sync,
        )

        try:
            async with AsyncSessionLocal() as session:
                try:
                    plan = await plan_kr_symbol_sectors_sync(
                        session,
                        industries_count=len(industries),
                        members=members,
                    )
                    summary = {
                        **plan.summary,
                        "mode": "commit",
                        "phase": "prewrite",
                    }
                    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
                    await apply_kr_symbol_sectors_sync(session, plan=plan)
                    await session.commit()
                except Exception:
                    await session.rollback()
                    raise
        except Exception as exc:
            logger.error("KR sector sync failed: %s", type(exc).__name__)
            print(json.dumps({"error": "sector_sync_failed"}, ensure_ascii=False))
            return 1
        print(json.dumps({"mode": "commit", "phase": "committed"}))
        return 0

    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    return 0


def main() -> int:
    args = parse_args()
    from app.core.cli import setup_logging_and_sentry

    setup_logging_and_sentry(service_name="sync_kr_symbol_sectors")
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
