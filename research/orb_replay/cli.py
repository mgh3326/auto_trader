"""CLI: ``python -m research.orb_replay --period {tuning,validation} --out DIR``.

Exit codes: 0 written; 2 usage, configuration or credentials refused before any
request; 1 a fetch or payload error (nothing is written for the failed run except
the validation marker, which records the attempt).
"""

from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import date
from pathlib import Path

import httpx

from . import report
from .fetch import (
    FetchError,
    MissingCredentials,
    build_client,
    fetch_session_bars,
    load_credentials,
)
from .rules import Bar, replay_symbol
from .sessions import PERIODS, xnys_sessions

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SYMBOLS = ("NVDA", "QQQ")


def _parse_symbols(text: str) -> tuple[str, ...]:
    symbols = tuple(part.strip().upper() for part in text.split(",") if part.strip())
    if not symbols or len(set(symbols)) != len(symbols):
        raise argparse.ArgumentTypeError(
            "symbols must be a non-empty, duplicate-free list"
        )
    return symbols


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m research.orb_replay", description=__doc__
    )
    parser.add_argument("--period", choices=sorted(PERIODS), required=True)
    parser.add_argument(
        "--open-validation",
        action="store_true",
        help="required for --period validation; records a marker so a second run is visible",
    )
    parser.add_argument(
        "--out", type=Path, required=True, help="output directory outside the repo"
    )
    parser.add_argument("--symbols", type=_parse_symbols, default=DEFAULT_SYMBOLS)
    parser.add_argument(
        "--request-pause",
        type=float,
        default=0.25,
        help="seconds slept between session requests (rate courtesy)",
    )
    return parser


def run(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    client_factory: Callable[[], httpx.Client] | None = None,
    repo_root: Path = REPO_ROOT,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Run the replay. ``client_factory``/``environ``/``sleep`` exist so tests inject no network."""
    args = _parser().parse_args(argv)
    if args.period == "validation" and not args.open_validation:
        print("validation refuses to run without --open-validation", file=sys.stderr)
        return 2
    try:
        out_dir = report.assert_outside_repo(args.out, repo_root)
    except ValueError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    try:
        key_id, secret = load_credentials(environ)
    except MissingCredentials as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2

    start, end = PERIODS[args.period]
    sessions = xnys_sessions(start, end)
    if not sessions:
        print("refused: the period has no XNYS sessions", file=sys.stderr)
        return 2

    marker_run: int | None = None
    if args.period == "validation":
        marker_run = report.open_validation_marker(out_dir)
        if marker_run > 1:
            print(
                f"warning: validation run {marker_run} for this output (see the marker file)",
                file=sys.stderr,
            )

    client = client_factory() if client_factory is not None else build_client()
    bars_by_symbol: dict[str, dict[date, list[Bar]]] = {
        symbol: {} for symbol in args.symbols
    }
    try:
        with client:
            for index, day in enumerate(sessions):
                if index and args.request_pause > 0:
                    sleep(args.request_pause)
                fetched = fetch_session_bars(
                    client,
                    symbols=args.symbols,
                    session_date=day,
                    key_id=key_id,
                    secret=secret,
                )
                for symbol in args.symbols:
                    bars_by_symbol[symbol][day] = list(fetched.get(symbol, []))
    except FetchError as exc:
        print(f"fetch failed: {exc}", file=sys.stderr)
        if marker_run is not None:
            report.close_validation_marker(out_dir, marker_run, "failed")
        return 1

    results = {
        symbol: replay_symbol(symbol, sessions, bars_by_symbol[symbol])
        for symbol in args.symbols
    }
    result = report.build_result(
        period=args.period,
        start=start,
        end=end,
        sessions=sessions,
        results=results,
    )
    manifest = report.build_manifest(sessions=sessions, bars_by_symbol=bars_by_symbol)
    report.write_outputs(out_dir, result=result, manifest=manifest)
    if marker_run is not None:
        report.close_validation_marker(out_dir, marker_run, "completed")
    print(f"wrote {out_dir} ({len(sessions)} sessions, {len(args.symbols)} symbols)")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    return run(argv)


if __name__ == "__main__":
    raise SystemExit(main())
