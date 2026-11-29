"""Command line for the US earnings gap-hold study (hk 7300).

Subcommands (all manual, none scheduled):

  fetch-benzinga   Benzinga earnings calendar by year -> raw snapshot JSON
  fetch-sec        SEC 8-K item 2.02 filings for a symbol list -> raw JSON
  run              corpus + events -> study report JSON (alpha and provider table)
  check-inputs     hash the input files and print them; reads no corpus data

Every `run` writes the input file hashes, the code SHA, the host name and the
survivorship label into its report. Nothing is written to the repository.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import subprocess
import sys
from datetime import date
from pathlib import Path

from .constants import (
    CALENDAR_MIN_SYMBOLS,
    CORPUS_ID,
    EXPLORATION_END,
    EXPLORATION_START,
)
from .events import benzinga_events, sec_events
from .fetch import (
    MissingCredential,
    SecFetchError,
    fetch_benzinga_earnings,
    fetch_sec_8k_2_02,
)

SURVIVORSHIP_LABEL = (
    "SURVIVORSHIP_BIASED: the corpus universe is a frozen snapshot of active "
    "US common stocks; results are biased optimistic and are exploration-only."
)


def _parse_date(text: str) -> date:
    return date.fromisoformat(text)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _code_sha() -> str:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
            cwd=Path(__file__).resolve().parent,
        )
        return out.stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def _read_symbols(path: Path) -> list[str]:
    symbols: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        token = line.strip().upper()
        if token and not token.startswith("#"):
            symbols.append(token)
    return sorted(set(symbols))


def cmd_fetch_benzinga(args: argparse.Namespace) -> int:
    from app.services.benzinga_http import BenzingaGateOff

    try:
        info = fetch_benzinga_earnings(args.out, start=args.start, end=args.end)
    except (MissingCredential, BenzingaGateOff) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(info, sort_keys=True))
    return 0


def cmd_fetch_sec(args: argparse.Namespace) -> int:
    try:
        info = fetch_sec_8k_2_02(
            _read_symbols(args.symbols_file), args.out, start=args.start, end=args.end
        )
    except MissingCredential as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except SecFetchError as exc:
        print(f"sec fetch failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(info, sort_keys=True))
    return 0


def cmd_check_inputs(args: argparse.Namespace) -> int:
    report = {}
    for name in ("symbols_file", "benzinga", "sec"):
        path = getattr(args, name, None)
        if path is not None:
            report[name] = {"path": str(path), "sha256": _sha256(Path(path))}
    print(json.dumps(report, indent=1, sort_keys=True))
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    from .corpus import read_session_aggregates
    from .study import run_study

    if not args.acknowledge_survivorship_bias:
        print(
            "refusing to run without --acknowledge-survivorship-bias. "
            + SURVIVORSHIP_LABEL,
            file=sys.stderr,
        )
        return 2

    symbols_path = Path(args.symbols_file)
    symbols = _read_symbols(symbols_path)
    universe = set(symbols)
    benzinga_doc = json.loads(Path(args.benzinga).read_text(encoding="utf-8"))
    sec_doc = json.loads(Path(args.sec).read_text(encoding="utf-8"))
    bz = benzinga_events(benzinga_doc, universe=universe)
    sec = sec_events(sec_doc, universe=universe)

    from .corpus import check_window

    eff_start, eff_end = check_window(args.start, args.end)
    aggs, read_stats = read_session_aggregates(
        Path(args.corpus_root),
        symbols,
        start=eff_start,
        end=eff_end,
        acknowledge_survivorship_bias=True,
        chunk_size=args.chunk_size,
    )

    result = run_study(aggs, bz, sec, calendar_min_symbols=args.calendar_min_symbols)
    providers = result.pop("providers")
    report = {
        "study": "hk-7300-us-earnings-gap",
        "label": SURVIVORSHIP_LABEL,
        "window": [eff_start.isoformat(), eff_end.isoformat()],
        "requested_window": [args.start.isoformat(), args.end.isoformat()],
        "corpus_id": CORPUS_ID,
        "run": {
            "code_sha": _code_sha(),
            "host": platform.node(),
            "calendar_min_symbols": args.calendar_min_symbols,
            "read": {
                "chunks": read_stats.chunks,
                "rows_read": read_stats.rows_read,
                "symbols_requested": read_stats.symbols_requested,
                "symbols_with_rows": read_stats.symbols_with_rows,
                "symbols_without_rows": read_stats.symbols_without_rows,
            },
            "inputs": {
                "symbols_file": {
                    "path": str(symbols_path),
                    "sha256": _sha256(symbols_path),
                },
                "benzinga": {
                    "path": str(args.benzinga),
                    "sha256": _sha256(Path(args.benzinga)),
                },
                "sec": {"path": str(args.sec), "sha256": _sha256(Path(args.sec))},
            },
        },
        # Alpha and provider scoring are separate tables by design.
        "alpha": result,
        "providers": providers,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=1, sort_keys=True), encoding="utf-8")
    print(
        json.dumps(
            {"out": str(out), "measured": result["measured_symbol_sessions"]},
            sort_keys=True,
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="research.us_earnings_gap", description=__doc__
    )
    sub = parser.add_subparsers(dest="command", required=True)

    fb = sub.add_parser(
        "fetch-benzinga", help="Benzinga earnings snapshot (needs BENZINGA_API_KEY)"
    )
    fb.add_argument("--start", type=_parse_date, default=EXPLORATION_START)
    fb.add_argument("--end", type=_parse_date, default=EXPLORATION_END)
    fb.add_argument("--out", type=Path, required=True)
    fb.set_defaults(func=cmd_fetch_benzinga)

    fs = sub.add_parser(
        "fetch-sec", help="SEC 8-K item 2.02 filings (needs SEC_EDGAR_USER_AGENT)"
    )
    fs.add_argument("--symbols-file", type=Path, required=True)
    fs.add_argument("--start", type=_parse_date, default=EXPLORATION_START)
    fs.add_argument("--end", type=_parse_date, default=EXPLORATION_END)
    fs.add_argument("--out", type=Path, required=True)
    fs.set_defaults(func=cmd_fetch_sec)

    ci = sub.add_parser(
        "check-inputs", help="hash input files without reading corpus data"
    )
    ci.add_argument("--symbols-file", type=Path)
    ci.add_argument("--benzinga", type=Path)
    ci.add_argument("--sec", type=Path)
    ci.set_defaults(func=cmd_check_inputs)

    run = sub.add_parser("run", help="run the study on the exploration window")
    run.add_argument(
        "--corpus-root",
        type=Path,
        required=True,
        help="us-intraday-corpus-v1 artifact root (contains dataset/freq=1m)",
    )
    run.add_argument("--symbols-file", type=Path, required=True)
    run.add_argument("--benzinga", type=Path, required=True)
    run.add_argument("--sec", type=Path, required=True)
    run.add_argument("--start", type=_parse_date, default=EXPLORATION_START)
    run.add_argument("--end", type=_parse_date, default=EXPLORATION_END)
    run.add_argument("--out", type=Path, required=True)
    run.add_argument("--calendar-min-symbols", type=int, default=CALENDAR_MIN_SYMBOLS)
    run.add_argument("--chunk-size", type=int, default=25)
    run.add_argument(
        "--acknowledge-survivorship-bias",
        action="store_true",
        help="required: confirms the survivorship-biased label has been read",
    )
    run.set_defaults(func=cmd_run)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
