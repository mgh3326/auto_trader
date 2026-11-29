"""Manual CLI for public perpetual venue comparison research."""

from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path

from research.binance_archive.archive import fetch_archives

from .analysis import analyze
from .fetch import capture


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="perp_xvenue")
    commands = parser.add_subparsers(dest="command", required=True)
    fetch = commands.add_parser("fetch", help="capture public perp data")
    fetch.add_argument(
        "--root", required=True, help="raw artifact directory outside this checkout"
    )
    fetch.add_argument(
        "--provider", choices=("okx", "bitget", "binance"), required=True
    )
    fetch.add_argument("--symbols", default="BTC,ETH")
    fetch.add_argument(
        "--series",
        choices=("trades", "book", "funding", "open_interest"),
        required=True,
    )
    fetch.add_argument("--start", required=True, help="timezone-aware ISO-8601 instant")
    fetch.add_argument("--end", required=True, help="timezone-aware ISO-8601 instant")
    fetch.add_argument(
        "--pause", type=float, default=1.0, help="seconds between requests (default 1)"
    )
    fetch.add_argument("--page", type=int, help="Bitget funding page cursor (1..100)")
    archive = commands.add_parser(
        "fetch-binance-archive",
        help="fetch checksummed monthly Binance USD-M funding files",
    )
    archive.add_argument(
        "--root", required=True, help="archive root outside this checkout"
    )
    archive.add_argument("--symbols", default="BTCUSDT,ETHUSDT")
    archive.add_argument("--from", dest="start_month", required=True, metavar="YYYY-MM")
    archive.add_argument("--to", dest="end_month", required=True, metavar="YYYY-MM")
    report = commands.add_parser("analyze", help="validate and compare captured JSON")
    report.add_argument("--root", required=True)
    report.add_argument("--funding-tolerance-seconds", type=int, default=60)
    report.add_argument(
        "--start", help="optional timezone-aware ISO-8601 analysis lower bound"
    )
    report.add_argument(
        "--end", help="optional timezone-aware ISO-8601 analysis upper bound"
    )
    report.add_argument("--output", help="write report JSON; stdout when omitted")
    args = parser.parse_args(argv)
    if args.command == "fetch":
        start, end = (
            datetime.fromisoformat(args.start),
            datetime.fromisoformat(args.end),
        )
        results = [
            capture(
                args.root,
                args.provider,
                symbol.strip().upper(),
                args.series,
                start,
                end,
                pause=args.pause,
                page=args.page,
            )
            for symbol in args.symbols.split(",")
            if symbol.strip()
        ]
        for result in results:
            print(
                f"{result.provider}\t{result.symbol}\t{result.series}\t{result.rows}\t{result.sha256}\t{result.path}"
            )
        return 0
    if args.command == "fetch-binance-archive":
        results = fetch_archives(
            Path(args.root),
            [
                symbol.strip().upper()
                for symbol in args.symbols.split(",")
                if symbol.strip()
            ],
            args.start_month,
            args.end_month,
            ["fundingRate"],
        )
        for item in results:
            print(
                f"{item.action}\t{item.kind}\t{item.symbol}\t{item.period}\t{item.sha256}\t{item.path}"
            )
        return 0
    start = datetime.fromisoformat(args.start) if args.start else None
    end = datetime.fromisoformat(args.end) if args.end else None
    if (
        (start and start.tzinfo is None)
        or (end and end.tzinfo is None)
        or (start and end and start >= end)
    ):
        parser.error("--start and --end must be ordered timezone-aware instants")
    result = analyze(
        args.root,
        funding_tolerance_ms=args.funding_tolerance_seconds * 1000,
        start_ms=int(start.timestamp() * 1000) if start else None,
        end_ms=int(end.timestamp() * 1000) if end else None,
    )
    rendered = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.output:
        Path(args.output).write_text(rendered, encoding="utf-8")
    else:
        print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
