"""Manual CLI for downloading research-only Binance public archives."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import cast

from .archive import KINDS, Kind, fetch_archives


def _comma_values(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="binance_archive")
    subparsers = parser.add_subparsers(dest="command", required=True)
    fetch = subparsers.add_parser(
        "fetch", help="fetch public historical Binance archives"
    )
    fetch.add_argument(
        "--root", required=True, help="artifact directory outside the git checkout"
    )
    fetch.add_argument(
        "--symbols", required=True, help="comma-separated uppercase symbols"
    )
    fetch.add_argument("--from", dest="start_month", required=True, metavar="YYYY-MM")
    fetch.add_argument("--to", dest="end_month", required=True, metavar="YYYY-MM")
    fetch.add_argument(
        "--kinds",
        required=True,
        help="comma-separated list: klines_1m,aggTrades,fundingRate",
    )
    args = parser.parse_args(argv)
    symbols = _comma_values(args.symbols)
    kinds = _comma_values(args.kinds)
    unknown = sorted(set(kinds) - set(KINDS))
    if unknown:
        parser.error(f"unknown kinds: {unknown}; choose from {KINDS}")
    results = fetch_archives(
        Path(args.root),
        symbols,
        args.start_month,
        args.end_month,
        cast(list[Kind], kinds),
    )
    for item in results:
        print(
            f"{item.action}\t{item.kind}\t{item.symbol}\t{item.period}\t"
            f"{item.sha256}\t{item.bytes}\t{item.rows if item.rows is not None else ''}\t{item.path}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
