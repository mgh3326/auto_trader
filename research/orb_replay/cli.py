"""CLI: ``python -m research.orb_replay --period {tuning,validation} --out DIR``.

Exit codes: 0 written; 2 usage, configuration or credentials refused before any
request; 1 a fetch or payload error (nothing is written for the failed run except
the validation marker, which records the attempt).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
import uuid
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
        "--test-look",
        type=int,
        help="registered test_looks sequence number required for validation",
    )
    parser.add_argument(
        "--exclude-dates",
        type=Path,
        help="UTF-8 file containing one already-seen YYYY-MM-DD date per line",
    )
    parser.add_argument(
        "--force-new-run-id",
        action="store_true",
        help="write to a fresh unique sibling directory even if --out already exists",
    )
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
    registry_path: Path | None = None,
) -> int:
    """Run the replay. ``client_factory``/``environ``/``sleep`` exist so tests inject no network."""
    args = _parser().parse_args(argv)
    if args.period == "validation" and not args.open_validation:
        print("validation refuses to run without --open-validation", file=sys.stderr)
        return 2
    if args.period == "validation":
        if args.test_look is None or args.test_look < 1:
            print(
                "validation refuses to run without a positive --test-look",
                file=sys.stderr,
            )
            return 2
        try:
            selected_registry = (
                registry_path or repo_root / "research/experiments/registry.json"
            )
            _require_registered_look(
                selected_registry,
                repo_root
                if registry_path is None
                else selected_registry.resolve().parents[2],
                args.test_look,
            )
        except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 2
    elif args.test_look is not None or args.exclude_dates is not None:
        print(
            "--test-look and --exclude-dates are only valid with --period validation",
            file=sys.stderr,
        )
        return 2
    try:
        requested_out_dir = report.assert_outside_repo(args.out, repo_root)
    except ValueError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    marker_base = requested_out_dir
    out_dir = requested_out_dir
    if args.force_new_run_id:
        out_dir = out_dir.with_name(f"{out_dir.name}-{uuid.uuid4().hex}")
    elif out_dir.exists():
        print(
            f"refused: output already exists: {out_dir}; choose a new --out or use --force-new-run-id",
            file=sys.stderr,
        )
        return 2
    try:
        excluded_dates = (
            _read_excluded_dates(args.exclude_dates) if args.exclude_dates else set()
        )
    except (OSError, UnicodeError, ValueError) as exc:
        print(f"refused: invalid --exclude-dates file: {exc}", file=sys.stderr)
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
    exploration_sessions = sorted(set(sessions) & excluded_dates)
    if args.period == "validation":
        sessions = [day for day in sessions if day not in excluded_dates]
    if not sessions:
        print("refused: no XNYS sessions remain after excluding dates", file=sys.stderr)
        return 2

    marker_run: int | None = None
    if args.period == "validation":
        try:
            marker_run = report.open_validation_marker(out_dir, marker_base=marker_base)
        except ValueError as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 2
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
            report.close_validation_marker(
                out_dir, marker_run, "failed", marker_base=marker_base
            )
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
        exploration_sessions=exploration_sessions,
    )
    manifest = report.build_manifest(
        sessions=sessions,
        bars_by_symbol=bars_by_symbol,
        exploration_sessions=exploration_sessions,
    )
    try:
        report.write_outputs(out_dir, result=result, manifest=manifest)
    except FileExistsError:
        if marker_run is not None:
            report.close_validation_marker(
                out_dir, marker_run, "failed", marker_base=marker_base
            )
        print(f"refused: output already exists: {out_dir}", file=sys.stderr)
        return 2
    if marker_run is not None:
        report.close_validation_marker(
            out_dir, marker_run, "completed", marker_base=marker_base
        )
    print(f"wrote {out_dir} ({len(sessions)} sessions, {len(args.symbols)} symbols)")
    return 0


def _read_excluded_dates(path: Path) -> set[date]:
    dates: set[date] = set()
    for line_number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        value = raw.strip()
        if not value or value.startswith("#"):
            continue
        try:
            parsed = date.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"line {line_number} must be YYYY-MM-DD") from exc
        if parsed.isoformat() != value:
            raise ValueError(f"line {line_number} must be YYYY-MM-DD")
        dates.add(parsed)
    return dates


def _require_registered_look(
    registry_path: Path, repo_root: Path, test_look: int
) -> None:
    """Require an immutable registry slot pinned to this exact rule source."""
    try:
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(
            f"cannot read {registry_path}; register a manifest with "
            "hashes.orb_replay_rule_sha256 and a complete test_looks record before validation"
        ) from exc
    hypotheses = registry.get("hypotheses") if type(registry) is dict else None
    if type(hypotheses) is not list:
        raise ValueError(f"{registry_path} must contain a hypotheses list")
    rule_path = Path(__file__).with_name("rules.py")
    rule_hash = hashlib.sha256(rule_path.read_bytes()).hexdigest()
    for hypothesis in hypotheses:
        if type(hypothesis) is not dict:
            continue
        relative_manifest = hypothesis.get("manifest")
        if not isinstance(relative_manifest, str):
            continue
        manifest_path = (repo_root / relative_manifest).resolve()
        try:
            manifest_path.relative_to(repo_root.resolve())
        except ValueError:
            continue
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        hashes = manifest.get("hashes") if type(manifest) is dict else None
        if (
            type(hashes) is not dict
            or hashes.get("orb_replay_rule_sha256") != rule_hash
        ):
            continue
        canonical = json.dumps(
            manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        manifest_hash = hashlib.sha256(canonical).hexdigest()
        if hypothesis.get("manifest_sha256") != manifest_hash:
            continue
        looks = hypothesis.get("test_looks")
        if (
            type(looks) is list
            and type(hypothesis.get("k")) is int
            and hypothesis["k"] == len(looks)
            and any(
                type(look) is dict
                and type(look.get("seq")) is int
                and look.get("seq") == test_look
                and look.get("manifest_sha256") == manifest_hash
                and isinstance(look.get("at"), str)
                and isinstance(look.get("report"), str)
                and isinstance(look.get("report_sha256"), str)
                and len(look["report_sha256"]) == 64
                and all(char in "0123456789abcdef" for char in look["report_sha256"])
                for look in looks
            )
        ):
            return
        raise ValueError(
            f"validation look {test_look} is not registered for rule {rule_hash}; "
            f"edit {registry_path}: append {{seq: {test_look}, at: YYYY-MM-DD, "
            f"manifest_sha256: {manifest_hash}, report: research/experiments/reports/<report>.md, "
            "report_sha256: <64-hex>}, then set k=len(test_looks) before opening validation"
        )
    raise ValueError(
        f"no registered experiment matches ORB rule sha256 {rule_hash}; register a "
        f"manifest containing hashes.orb_replay_rule_sha256={rule_hash}, then edit "
        f"{registry_path} with a hypothesis whose manifest_sha256 is that manifest's "
        "canonical SHA-256 and append this complete test_looks record before opening: "
        f"{{seq: {test_look}, at: YYYY-MM-DD, manifest_sha256: <manifest-sha256>, "
        "report: research/experiments/reports/<report>.md, "
        "report_sha256: <sha256-of-report>}; set k=len(test_looks)"
    )


def main(argv: Sequence[str] | None = None) -> int:
    return run(argv)


if __name__ == "__main__":
    raise SystemExit(main())
