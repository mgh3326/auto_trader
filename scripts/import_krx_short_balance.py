#!/usr/bin/env python3
"""Import the operator-extracted KRX short-balance file (hk 7347).

Manual lever. Dry-run is the default: it parses and reports counts and never opens a
database session. ``--commit`` writes the valid rows through
``app.services.krx_short_balance.store`` in one transaction; a rerun inserts zero rows.
The extract stays outside git; only aggregate counts are printed.

Exit codes: 0 every row was valid, 1 any row was rejected (counted by reason) or the
commit failed, 2 usage or format error.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from app.services.krx_short_balance.availability import CachedAvailability
from app.services.krx_short_balance.parser import (
    ExtractFormatError,
    ExtractReport,
    iter_import_rows,
    sha256_file,
)

EXIT_OK = 0
EXIT_REJECTED = 1
EXIT_USAGE = 2
DEFAULT_CHUNK_ROWS = 1000


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Import the KRX MDCSTAT30501 operator extract (gzip CSV)."
    )
    parser.add_argument("path", type=Path, help="Path to the .csv.gz extract.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run", action="store_true", help="Parse and report (default)."
    )
    mode.add_argument("--commit", action="store_true", help="Insert the valid rows.")
    parser.add_argument(
        "--chunk-rows",
        type=int,
        default=DEFAULT_CHUNK_ROWS,
        help="Rows per insert statement (default 1000).",
    )
    args = parser.parse_args(argv)
    args.dry_run = not args.commit
    return args


async def _commit(path: Path, sha: str, chunk_rows: int, report: ExtractReport) -> int:
    from app.core.db import AsyncSessionLocal
    from app.services.krx_short_balance.store import insert_rows

    now = datetime.now(UTC)
    inserted = 0
    async with AsyncSessionLocal() as session:
        try:
            batch: list[dict] = []
            for row in iter_import_rows(path, report, CachedAvailability()):
                batch.append(row.as_values(source_sha256=sha, first_received_at=now))
                if len(batch) >= chunk_rows:
                    inserted += await insert_rows(session, batch)
                    batch = []
            if batch:
                inserted += await insert_rows(session, batch)
            await session.commit()
        except Exception:
            await session.rollback()
            raise
    return inserted


def run(args: argparse.Namespace) -> int:
    path: Path = args.path
    if not path.is_file():
        print(json.dumps({"error": "extract path is not a file"}))
        return EXIT_USAGE
    if args.chunk_rows < 1:
        print(json.dumps({"error": "--chunk-rows must be >= 1"}))
        return EXIT_USAGE
    sha = sha256_file(path)
    report = ExtractReport()
    summary: dict = {"file": path.name, "sha256": sha}
    try:
        if args.dry_run:
            summary["mode"] = "dry-run"
            for _ in iter_import_rows(path, report, CachedAvailability()):
                pass
        else:
            summary["mode"] = "commit"
            inserted = asyncio.run(_commit(path, sha, args.chunk_rows, report))
            summary["inserted"] = inserted
            summary["already_present"] = report.valid - inserted
    except ExtractFormatError as exc:
        summary["error"] = str(exc)
        summary["report"] = report.as_dict()
        print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
        return EXIT_USAGE
    except Exception as exc:
        summary["error"] = type(exc).__name__
        summary["report"] = report.as_dict()
        print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
        return EXIT_REJECTED
    summary["report"] = report.as_dict()
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    return EXIT_OK if report.as_dict()["rejected_total"] == 0 else EXIT_REJECTED


def main(argv: list[str] | None = None) -> int:
    return run(parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
