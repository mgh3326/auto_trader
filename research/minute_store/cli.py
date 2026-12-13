"""research minute store CLI.

export RESEARCH_PG_DSN=...   # from Infisical /research-db; never printed
uv run python -m research.minute_store.cli init [--no-compression-policy]
uv run python -m research.minute_store.cli load-us-corpus --root ~/work/herdr-artifacts/us-intraday-corpus-v1 [--dry-run]
uv run python -m research.minute_store.cli load-toss --root <toss-phase2-staging> [--dry-run]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from .db import DsnMissing, PgStore, Store
from .loading import LoaderRefused, NullStore
from .toss_staging import load_toss_staging
from .us_corpus import load_us_corpus

StoreFactory = Callable[[], Awaitable[Any]]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="minute_store")
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init", help="apply schema.sql (+ compression.sql)")
    init.add_argument("--no-compression-policy", action="store_true")
    us = sub.add_parser("load-us-corpus")
    us.add_argument("--root", required=True, type=Path)
    us.add_argument("--freq", default="1m")
    toss = sub.add_parser("load-toss")
    toss.add_argument("--root", required=True, type=Path)
    toss.add_argument("--symbols", help="comma separated; default all")
    for p in (us, toss):
        p.add_argument("--dry-run", action="store_true", help="read and check, no DB")
        p.add_argument("--limit", type=int, help="max new files/symbols this run")
    return parser


async def _run(args: argparse.Namespace, make_store: StoreFactory) -> int:
    if args.command == "init":
        store = await make_store()
        try:
            await store.init_schema(compression=not args.no_compression_policy)
        finally:
            await store.close()
        print(json.dumps({"init": "ok", "compression": not args.no_compression_policy}))
        return 0

    store: Store = NullStore() if args.dry_run else await make_store()  # type: ignore[assignment]
    try:
        if args.command == "load-us-corpus":
            report = await load_us_corpus(
                store, args.root, freq=args.freq, limit_files=args.limit
            )
        else:
            symbols = (
                [s.strip() for s in args.symbols.split(",")] if args.symbols else None
            )
            report = await load_toss_staging(
                store, args.root, symbols=symbols, limit_symbols=args.limit
            )
    except LoaderRefused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    finally:
        await store.close()
    print(json.dumps(report.as_dict(), indent=2, sort_keys=True, default=str))
    return 0 if report.ok else 1


def main(
    argv: list[str] | None = None, *, make_store: StoreFactory = PgStore.connect
) -> int:
    args = _parser().parse_args(argv)
    try:
        return asyncio.run(_run(args, make_store))
    except DsnMissing as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
