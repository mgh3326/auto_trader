#!/usr/bin/env python3
"""hk 8730: copy the legacy ``fnguide_*`` snapshots into the data-type tables.

    uv run python -m scripts.backfill_financial_data \\
        [--symbols 005930,000660 | --limit N] [--commit]

Default is a dry run: it reads the legacy tables and reports what the mapping yields
(snapshots, cells, statement and estimate facts, what is not mapped) and writes nothing.
It is also the verification before promotion: it exits 0 only when no legacy snapshot is
missing from the target, none has a conflicting (not imported from it) page-day claim,
and every mapped fact has its confirmation; otherwise it exits 3 and the report counts
each case. ``--commit`` replays every legacy snapshot, oldest first per symbol, through
the same writer the collector uses, with ``backfilled = true`` and the original times.
A rerun inserts no observation and no row twice. One transaction per symbol. A commit
run exits 3 when it met a conflicting page-day claim (it never overwrites one).

The legacy tables are not changed and not dropped.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys

from sqlalchemy import select

_CODE_RE = re.compile(r"[0-9]{6}")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--symbols", default="", help="comma-separated six-digit codes")
    source.add_argument("--limit", type=int, default=None, help="first N symbols")
    parser.add_argument(
        "--commit", action="store_true", help="write (default: dry run)"
    )
    return parser


async def _run(args: argparse.Namespace) -> int:
    from app.core.db import AsyncSessionLocal
    from app.models.fnguide import FnguideSnapshot
    from app.services.financial_data.backfill import BackfillReport, backfill_symbols

    report = BackfillReport()
    async with AsyncSessionLocal() as session:
        if args.symbols:
            symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
            if any(not _CODE_RE.fullmatch(s) for s in symbols):
                raise ValueError("symbols must be six digits")
        else:
            query = (
                select(FnguideSnapshot.symbol)
                .distinct()
                .order_by(FnguideSnapshot.symbol)
            )
            if args.limit is not None:
                query = query.limit(args.limit)
            symbols = list((await session.scalars(query)).all())
    for symbol in symbols:
        async with AsyncSessionLocal() as session:
            if args.commit:
                async with session.begin():
                    await backfill_symbols(
                        session, [symbol], commit=True, report=report
                    )
            else:
                await backfill_symbols(session, [symbol], commit=False, report=report)
    payload = {"mode": "commit" if args.commit else "dry-run", **report.as_dict()}
    if args.commit:
        # The counts are what the target held before this run wrote; only a
        # conflicting claim is still a failure afterwards.
        payload.pop("verified")
        exit_code = 3 if report.conflicting_in_target else 0
    else:
        exit_code = 0 if report.verified else 3
    json.dump(payload, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    return exit_code


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        return asyncio.run(_run(args))
    except ValueError as error:
        print(f"usage error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
