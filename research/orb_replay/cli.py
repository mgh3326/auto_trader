"""CLI: ``python -m research.orb_replay --period {tuning,validation} --out DIR``.

Exit codes: 0 written; 2 usage, configuration or credentials refused before any
request; 1 a fetch or payload error (nothing is written for the failed run except
the validation marker, which records the attempt).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from . import report
from .capital import daily_capital_metrics
from .fetch import (
    FetchError,
    MissingCredentials,
    build_client,
    fetch_session_bars,
    fetch_session_quotes,
    load_credentials,
)
from .rules import ET, Bar, replay_symbol, session_completeness
from .sessions import PERIODS, SHADOW_START, xnys_sessions

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SYMBOLS = ("NVDA", "QQQ")
_SAMPLE_HASH_KEYS = (
    "orb_replay_sessions_sha256",
    "orb_replay_symbols_sha256",
    "orb_replay_excluded_dates_sha256",
)
_SHADOW_HASH_FILES = {
    "orb_replay_rule_sha256": "rules.py",
    "orb_replay_daily_capital_sha256": "capital.py",
    "orb_replay_cli_sha256": "cli.py",
    "orb_replay_report_sha256": "report.py",
    "orb_replay_fetch_sha256": "fetch.py",
    "orb_replay_sessions_code_sha256": "sessions.py",
}


@dataclass(frozen=True)
class RegisteredLook:
    hypothesis_id: str
    manifest_sha256: str
    test_look: int
    sample_hashes: Mapping[str, str]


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
    parser.add_argument("--period", choices=sorted((*PERIODS, "shadow")), required=True)
    parser.add_argument(
        "--open-validation",
        action="store_true",
        help="required for --period validation; records a marker so a second run is visible",
    )
    parser.add_argument(
        "--finalize-shadow",
        action="store_true",
        help="open the single registered final 40-valid-session shadow result",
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
    claim_dir: Path | None = None,
    today: date | None = None,
) -> int:
    """Run the replay. ``client_factory``/``environ``/``sleep`` exist so tests inject no network."""
    args = _parser().parse_args(argv)
    if args.period == "shadow":
        return _run_shadow(
            args,
            environ=environ,
            client_factory=client_factory,
            repo_root=repo_root,
            sleep=sleep,
            registry_path=registry_path,
            claim_dir=claim_dir,
            today=today,
        )
    if args.finalize_shadow:
        print("--finalize-shadow is only valid with --period shadow", file=sys.stderr)
        return 2
    if args.period == "validation" and not args.open_validation:
        print("validation refuses to run without --open-validation", file=sys.stderr)
        return 2
    registered_look: RegisteredLook | None = None
    if args.period == "validation":
        if args.test_look is None or args.test_look < 1:
            print(
                f"{args.period} refuses to run without a positive --test-look",
                file=sys.stderr,
            )
            return 2
        try:
            selected_registry = (
                registry_path or repo_root / "research/experiments/registry.json"
            )
            registered_look = _require_registered_look(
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
    start, end = PERIODS[args.period]
    sealed_sessions = xnys_sessions(start, end)
    if not sealed_sessions:
        print("refused: the period has no XNYS sessions", file=sys.stderr)
        return 2
    exploration_sessions = sorted(set(sealed_sessions) & excluded_dates)
    if args.period == "validation":
        if registered_look is None:
            print(
                f"refused: {args.period} registration is unavailable", file=sys.stderr
            )
            return 2
        actual_sample = _validation_sample_hashes(
            sealed_sessions, args.symbols, exploration_sessions
        )
        mismatches = [
            f"{key}: registered={registered_look.sample_hashes.get(key)!r}, "
            f"requested={actual_sample[key]}"
            for key in _SAMPLE_HASH_KEYS
            if registered_look.sample_hashes.get(key) != actual_sample[key]
        ]
        if mismatches:
            print(
                "refused: validation sample differs from the registered manifest "
                f"{registered_look.manifest_sha256}: "
                + "; ".join(mismatches)
                + "; register a new sealed manifest/look for the requested sample",
                file=sys.stderr,
            )
            return 2
        sessions = [day for day in sealed_sessions if day not in excluded_dates]
        if not sessions:
            print(
                "refused: no XNYS sessions remain after excluding dates",
                file=sys.stderr,
            )
            return 2
    else:
        sessions = sealed_sessions
    if not sessions:
        print("refused: no XNYS sessions remain after excluding dates", file=sys.stderr)
        return 2

    if args.period == "validation":
        try:
            report.validate_validation_marker(out_dir, marker_base=marker_base)
        except (OSError, ValueError) as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 2

    try:
        key_id, secret = load_credentials(environ)
    except MissingCredentials as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2

    if args.period == "validation":
        assert registered_look is not None
        try:
            _claim_validation_look(
                registered_look,
                claim_dir or _default_claim_dir(),
            )
        except (FileExistsError, OSError, ValueError) as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 2

    marker_run: int | None = None
    if args.period == "validation":
        try:
            marker_run = report.open_validation_marker(out_dir, marker_base=marker_base)
        except (OSError, ValueError) as exc:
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
    daily_capital = (
        daily_capital_metrics(
            sessions=sessions,
            results=results,
            derive_sample_size=args.period == "tuning",
        )
        if set(args.symbols) == set(DEFAULT_SYMBOLS)
        else None
    )
    result = report.build_result(
        period=args.period,
        start=start,
        end=end,
        sessions=sessions,
        results=results,
        exploration_sessions=exploration_sessions,
        daily_capital=daily_capital,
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


def _run_shadow(
    args: argparse.Namespace,
    *,
    environ: Mapping[str, str] | None,
    client_factory: Callable[[], httpx.Client] | None,
    repo_root: Path,
    sleep: Callable[[float], None],
    registry_path: Path | None,
    claim_dir: Path | None,
    today: date | None,
) -> int:
    """Collect operational shadow coverage; calculate P&L only on finalization."""
    current_date = today or datetime.now(ET).date()
    if current_date < SHADOW_START:
        print(
            f"shadow refuses to read dates before {SHADOW_START.isoformat()} ET",
            file=sys.stderr,
        )
        return 2
    if args.open_validation or args.test_look or args.exclude_dates:
        print(
            "shadow does not accept validation look options",
            file=sys.stderr,
        )
        return 2
    if tuple(args.symbols) != tuple(sorted(DEFAULT_SYMBOLS)):
        print("shadow requires exactly NVDA and QQQ", file=sys.stderr)
        return 2
    try:
        out_dir = report.assert_outside_repo(args.out, repo_root)
    except ValueError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    if out_dir.exists():
        print(f"refused: output already exists: {out_dir}", file=sys.stderr)
        return 2

    registered_look: RegisteredLook | None = None
    if args.finalize_shadow:
        try:
            selected_registry = (
                registry_path or repo_root / "research/experiments/registry.json"
            )
            registered_look = _require_shadow_look(
                selected_registry,
                repo_root
                if registry_path is None
                else selected_registry.resolve().parents[2],
            )
        except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 2
    try:
        key_id, secret = load_credentials(environ)
    except MissingCredentials as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2

    scheduled = xnys_sessions(SHADOW_START, current_date)
    if not scheduled:
        print(
            "refused: no XNYS sessions have elapsed in the shadow window",
            file=sys.stderr,
        )
        return 2
    snapshot_path = out_dir.with_name(f"{out_dir.name}.shadow-input.json")
    snapshot_sha256: str | None = None
    if args.finalize_shadow and snapshot_path.exists():
        try:
            scanned, bars_by_symbol = _read_shadow_snapshot(snapshot_path)
        except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
            print(f"refused: invalid frozen shadow input: {exc}", file=sys.stderr)
            return 2
    else:
        client = client_factory() if client_factory is not None else build_client()
        bars_by_symbol: dict[str, dict[date, list[Bar]]] = {
            symbol: {} for symbol in args.symbols
        }
        scanned = []
        common_sessions: list[date] = []
        try:
            with client:
                for index, day in enumerate(scheduled):
                    if index and args.request_pause > 0:
                        sleep(args.request_pause)
                    fetched = fetch_session_bars(
                        client,
                        symbols=args.symbols,
                        session_date=day,
                        key_id=key_id,
                        secret=secret,
                    )
                    scanned.append(day)
                    day_complete = True
                    for symbol in args.symbols:
                        bars = list(fetched.get(symbol, []))
                        bars_by_symbol[symbol][day] = bars
                        if session_completeness(day, bars) is not None:
                            day_complete = False
                    if day_complete:
                        common_sessions.append(day)
                    if args.finalize_shadow and len(common_sessions) == 40:
                        break
        except FetchError as exc:
            print(f"fetch failed: {exc}", file=sys.stderr)
            return 1

        excluded = _shadow_exclusions(scanned, bars_by_symbol, args.symbols)
        if not args.finalize_shadow:
            try:
                report.write_shadow_operations(
                    out_dir,
                    start=SHADOW_START,
                    through=scanned[-1],
                    scheduled=scanned,
                    common_sessions=common_sessions,
                    excluded=excluded,
                    target_sessions=40,
                )
            except (OSError, FileExistsError) as exc:
                print(
                    f"refused: cannot write shadow operations report: {type(exc).__name__}",
                    file=sys.stderr,
                )
                return 2
            print(
                f"wrote operational shadow report {out_dir} ({len(common_sessions)}/40 valid sessions)"
            )
            return 0

        if len(common_sessions) != 40:
            print(
                f"refused: only {len(common_sessions)} common complete sessions are available; need 40; no look consumed",
                file=sys.stderr,
            )
            return 2
        snapshot_payload = _shadow_snapshot_payload(scanned, bars_by_symbol)
        try:
            snapshot_sha256 = _write_or_verify_shadow_snapshot(
                snapshot_path, snapshot_payload
            )
        except (OSError, ValueError) as exc:
            print(f"refused: cannot freeze shadow input: {exc}", file=sys.stderr)
            return 2

    common_sessions, excluded = _validate_shadow_snapshot(
        scanned, bars_by_symbol, args.symbols
    )
    snapshot_sha256 = hashlib.sha256(snapshot_path.read_bytes()).hexdigest()
    if scanned[-1] > current_date:
        print(
            "refused: frozen shadow input extends beyond the current ET date",
            file=sys.stderr,
        )
        return 2
    if len(common_sessions) != 40:
        print(
            f"refused: frozen input has {len(common_sessions)} common complete sessions; need 40; no look consumed",
            file=sys.stderr,
        )
        return 2
    if not args.finalize_shadow:
        # This branch is only possible for a malformed caller state.
        return 2
    if registered_look is None:
        print(
            "refused: terminal shadow look registration is unavailable", file=sys.stderr
        )
        return 2
    try:
        _claim_validation_look(registered_look, claim_dir or _default_claim_dir())
    except (FileExistsError, OSError, ValueError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2

    # The validated immutable in-memory snapshot is opened for scoring only now.
    quote_evidence: dict[tuple[str, date, int], dict[str, Any]] = {}
    quote_client = client_factory() if client_factory is not None else build_client()
    with quote_client:
        for day_index, day in enumerate(common_sessions):
            if day_index and args.request_pause > 0:
                sleep(args.request_pause)
            for symbol in args.symbols:
                try:
                    quotes = fetch_session_quotes(
                        quote_client,
                        symbol=symbol,
                        session_date=day,
                        key_id=key_id,
                        secret=secret,
                    )
                except FetchError:
                    quotes = []
                quote_evidence[(symbol, day, 1)] = {"quotes": quotes}

    results = _shadow_results(scanned, common_sessions, bars_by_symbol, excluded)
    daily_capital = daily_capital_metrics(
        sessions=scanned, results=results, derive_sample_size=False
    )
    costs = daily_capital["costs"]
    primary = next(item for item in costs if item["cost_bp"] == 10)
    h1, h2 = (
        primary["bootstrap"]["H1"]["blocks"]["5"],
        primary["bootstrap"]["H2"]["blocks"]["5"],
    )
    n2_absolute = primary["n2_mean_bp_per_day"]
    missing_hold = daily_capital["decision"]["hold_for_missing_common_sessions"]
    if missing_hold:
        verdict = "redesign"
    elif h1["upper_97_5_bp_per_day"] < Decimal(2) and h2[
        "upper_97_5_bp_per_day"
    ] < Decimal(2):
        verdict = "discard"
    elif (
        h1["lower_97_5_bp_per_day"] > Decimal(2)
        and h2["lower_97_5_bp_per_day"] > Decimal(2)
        and n2_absolute is not None
        and n2_absolute >= 0
    ):
        verdict = "separate confirmation"
    else:
        verdict = "redesign"
    shadow_decision = daily_capital.get("decision")
    if isinstance(shadow_decision, dict):
        shadow_decision.pop("n2_adoptable_on_h2_alone", None)
        for hypothesis in ("H1", "H2"):
            status = shadow_decision.pop(hypothesis)
            shadow_decision[f"{hypothesis}_descriptive"] = {
                "pass": "bounds_above_threshold",
                "below_target": "bounds_below_threshold",
                "inconclusive": "bounds_overlap_threshold",
            }[status]
        shadow_decision["n2_nonnegative_for_separate_confirmation"] = (
            n2_absolute is not None and n2_absolute >= 0
        )
    daily_capital["shadow_verdict"] = {
        "value": verdict,
        "decision_rule": "descriptive 5-session block-bootstrap bounds at 10 bp against +2 bp/day; N=2 nonnegative absolute return is reported only for possible separate confirmation",
        "missing_sessions_hold": missing_hold,
        "adoption_evidence": False,
        "reusable_for_later_confirmation": False,
    }
    results = _attach_quote_evidence(results, quote_evidence)
    final = report.build_result(
        period="shadow",
        start=SHADOW_START,
        end=scanned[-1],
        sessions=scanned,
        results=results,
        daily_capital=daily_capital,
        shadow_metadata={
            "valid_sessions": [day.isoformat() for day in common_sessions],
            "required_valid_sessions": 40,
            "scheduled_sessions_examined": len(scanned),
            "excluded_by_symbol": excluded,
            "first_received_at": "unavailable",
            "data_latency_ms": "unavailable",
            "exploration_sessions_mixed": False,
            "paper_trial_record_separate": True,
            "adoption_evidence": False,
            "reusable_for_later_confirmation": False,
            "detection_target_bp_per_day": "7",
            "decision_threshold_bp_per_day": "2",
            "input_snapshot_sha256": snapshot_sha256,
        },
        experiment_metadata={
            "hypothesis_id": registered_look.hypothesis_id,
            "manifest_sha256": registered_look.manifest_sha256,
            "test_look": registered_look.test_look,
            "cumulative_k": registered_look.test_look,
        },
    )
    input_manifest = report.build_manifest(
        sessions=scanned, bars_by_symbol=bars_by_symbol
    )
    try:
        report.write_outputs(out_dir, result=final, manifest=input_manifest)
    except (OSError, FileExistsError) as exc:
        print(
            f"refused: cannot write final shadow report: {type(exc).__name__}",
            file=sys.stderr,
        )
        return 2
    print(
        f"wrote final shadow report {out_dir} (40 common complete sessions; verdict={verdict})"
    )
    return 0


def _shadow_exclusions(
    sessions: Sequence[date],
    bars_by_symbol: Mapping[str, Mapping[date, Sequence[Bar]]],
    symbols: Sequence[str],
) -> dict[str, list[dict[str, str]]]:
    excluded: dict[str, list[dict[str, str]]] = {symbol: [] for symbol in symbols}
    common = {
        day
        for day in sessions
        if all(
            session_completeness(day, bars_by_symbol[symbol].get(day, ())) is None
            for symbol in symbols
        )
    }
    for symbol in symbols:
        for day in sessions:
            reason = session_completeness(day, bars_by_symbol[symbol].get(day, ()))
            if reason is not None:
                excluded[symbol].append(
                    {"session_date": day.isoformat(), "reason": reason}
                )
            elif day not in common:
                excluded[symbol].append(
                    {
                        "session_date": day.isoformat(),
                        "reason": "other_symbol_incomplete",
                    }
                )
    return excluded


def _shadow_results(
    scheduled: Sequence[date],
    common: Sequence[date],
    bars_by_symbol: Mapping[str, Mapping[date, Sequence[Bar]]],
    excluded: Mapping[str, Sequence[Mapping[str, str]]],
) -> dict[str, dict[int, Any]]:
    from dataclasses import replace

    results: dict[str, dict[int, Any]] = {}
    excluded_dates = set(scheduled) - set(common)
    for symbol in DEFAULT_SYMBOLS:
        scored = replay_symbol(
            symbol,
            common,
            {day: list(bars_by_symbol[symbol].get(day, ())) for day in common},
        )
        reasons = {
            date.fromisoformat(item["session_date"]): item["reason"]
            for item in excluded[symbol]
        }
        incomplete = tuple((day, reasons[day]) for day in sorted(excluded_dates))
        results[symbol] = {
            n: replace(
                result,
                sessions=len(scheduled),
                incomplete_days=len(incomplete),
                incomplete=incomplete,
            )
            for n, result in scored.items()
        }
    return results


def _shadow_snapshot_payload(
    sessions: Sequence[date],
    bars_by_symbol: Mapping[str, Mapping[date, Sequence[Bar]]],
) -> dict[str, Any]:
    return {
        "schema": "orb-replay-shadow-input/v1",
        "start": SHADOW_START.isoformat(),
        "sessions": [day.isoformat() for day in sessions],
        "symbols": {
            symbol: {
                day.isoformat(): [
                    {
                        "start": bar.start.isoformat(),
                        "open": format(bar.open, "f"),
                        "high": format(bar.high, "f"),
                        "low": format(bar.low, "f"),
                        "close": format(bar.close, "f"),
                        "volume": None
                        if bar.volume is None
                        else format(bar.volume, "f"),
                    }
                    for bar in bars_by_symbol[symbol].get(day, ())
                ]
                for day in sessions
            }
            for symbol in DEFAULT_SYMBOLS
        },
    }


def _write_or_verify_shadow_snapshot(path: Path, payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, indent=2) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        if path.read_text(encoding="utf-8") != encoded:
            raise ValueError("a different frozen snapshot already exists at this path")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _read_shadow_snapshot(
    path: Path,
) -> tuple[list[date], dict[str, dict[date, list[Bar]]]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if (
        type(payload) is not dict
        or payload.get("schema") != "orb-replay-shadow-input/v1"
    ):
        raise ValueError("unexpected snapshot schema")
    if payload.get("start") != SHADOW_START.isoformat():
        raise ValueError("snapshot start does not match the sealed shadow start")
    sessions = [date.fromisoformat(value) for value in payload.get("sessions", [])]
    if not sessions or sessions != sorted(set(sessions)):
        raise ValueError("snapshot sessions must be sorted and unique")
    expected = xnys_sessions(SHADOW_START, sessions[-1])
    if sessions != expected:
        raise ValueError(
            "snapshot dates are not a contiguous XNYS span from the shadow start"
        )
    symbol_payload = payload.get("symbols")
    if type(symbol_payload) is not dict or set(symbol_payload) != set(DEFAULT_SYMBOLS):
        raise ValueError("snapshot must contain exactly NVDA and QQQ")
    bars: dict[str, dict[date, list[Bar]]] = {symbol: {} for symbol in DEFAULT_SYMBOLS}
    for symbol in DEFAULT_SYMBOLS:
        rows_by_day = symbol_payload[symbol]
        if type(rows_by_day) is not dict or set(rows_by_day) != {
            day.isoformat() for day in sessions
        }:
            raise ValueError(f"snapshot dates are incomplete for {symbol}")
        for day in sessions:
            parsed = []
            for row in rows_by_day[day.isoformat()]:
                try:
                    parsed.append(
                        Bar(
                            start=datetime.fromisoformat(row["start"]),
                            open=Decimal(row["open"]),
                            high=Decimal(row["high"]),
                            low=Decimal(row["low"]),
                            close=Decimal(row["close"]),
                            volume=None
                            if row["volume"] is None
                            else Decimal(row["volume"]),
                        )
                    )
                except (KeyError, TypeError, ValueError) as exc:
                    raise ValueError(
                        f"snapshot has malformed {symbol} bar data"
                    ) from exc
            bars[symbol][day] = parsed
    common, _ = _validate_shadow_snapshot(sessions, bars, DEFAULT_SYMBOLS)
    if len(common) != 40 or common[-1] != sessions[-1]:
        raise ValueError(
            "snapshot must end exactly at its 40th common-complete session"
        )
    return sessions, bars


def _validate_shadow_snapshot(
    sessions: Sequence[date],
    bars: Mapping[str, Mapping[date, Sequence[Bar]]],
    symbols: Sequence[str],
) -> tuple[list[date], dict[str, list[dict[str, str]]]]:
    excluded = _shadow_exclusions(sessions, bars, symbols)
    excluded_dates = {
        date.fromisoformat(row["session_date"])
        for rows in excluded.values()
        for row in rows
    }
    common = [day for day in sessions if day not in excluded_dates]
    return common, excluded


def _attach_quote_evidence(
    results: Mapping[str, Mapping[int, Any]],
    quote_evidence: Mapping[tuple[str, date, int], Mapping[str, Any]],
) -> dict[str, dict[int, Any]]:
    """Attach first SIP ask/bid quotes after entry/exit times without repricing trades."""
    updated: dict[str, dict[int, Any]] = {}
    from dataclasses import replace
    from datetime import time as datetime_time
    from decimal import InvalidOperation

    for symbol, by_n in results.items():
        updated[symbol] = {}
        for n, result in by_n.items():
            trades = []
            for trade in result.trades:
                raw_quotes = quote_evidence[(symbol, trade.session_date, 1)]["quotes"]
                parsed = []
                for raw in raw_quotes:
                    try:
                        stamp = datetime.fromisoformat(raw["t"]).astimezone(ET)
                        ask, bid = Decimal(str(raw["ap"])), Decimal(str(raw["bp"]))
                    except (KeyError, TypeError, ValueError, InvalidOperation):
                        continue
                    if ask > 0 and bid > 0:
                        parsed.append((stamp, ask, bid))
                entry_at = datetime.combine(
                    trade.session_date,
                    datetime_time.fromisoformat(trade.entry_time),
                    tzinfo=ET,
                )
                exit_at = datetime.combine(
                    trade.session_date,
                    datetime_time.fromisoformat(trade.exit_time),
                    tzinfo=ET,
                )
                entry = next(
                    (
                        row
                        for row in parsed
                        if entry_at <= row[0] <= entry_at + timedelta(seconds=1)
                    ),
                    None,
                )
                exit_quote = next(
                    (
                        row
                        for row in parsed
                        if exit_at <= row[0] <= exit_at + timedelta(seconds=1)
                    ),
                    None,
                )
                evidence = {
                    "entry": _quote_comparison(entry, trade.entry_price, "ask"),
                    "exit": _quote_comparison(exit_quote, trade.exit_price, "bid"),
                    "first_received_at": "unavailable",
                    "data_latency_ms": "unavailable",
                    "latency_basis": "Alpaca historical bars do not expose first_received_at; no research DB read was performed",
                }
                trades.append(replace(trade, quote_evidence=evidence))
            updated[symbol][n] = replace(result, trades=tuple(trades))
    return updated


def _quote_comparison(quote: Any, bar_price: Decimal, side: str) -> dict[str, Any]:
    if quote is None:
        return {
            "status": "unavailable",
            "quote_time_et": "unavailable",
            "quote_price": None,
            "bar_assumed_price": format(bar_price, "f"),
            "side": side,
        }
    stamp, ask, bid = quote
    price = ask if side == "ask" else bid
    delta = (price / bar_price - 1) * Decimal(10000)
    return {
        "status": "available",
        "quote_time_et": stamp.isoformat(),
        "quote_price": format(price, "f"),
        "bar_assumed_price": format(bar_price, "f"),
        "quote_minus_bar_bp": format(delta, "f"),
        "side": side,
    }


def _require_shadow_look(registry_path: Path, repo_root: Path) -> RegisteredLook:
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    for hypothesis in registry.get("hypotheses", []):
        if type(hypothesis) is not dict or hypothesis.get("id") != "HK-7245-ORB":
            continue
        manifest_path = (repo_root / hypothesis["manifest"]).resolve()
        manifest_path.relative_to(repo_root.resolve())
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        canonical = json.dumps(
            manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        manifest_hash = hashlib.sha256(canonical).hexdigest()
        if (
            manifest.get("status") != "sealed"
            or hypothesis.get("manifest_sha256") != manifest_hash
        ):
            raise ValueError("shadow requires the exact sealed HK-7245-ORB manifest")
        period = manifest.get("splits", {}).get("test", {}).get("period", {})
        if period != {
            "kind": "valid_session_count",
            "start": "2026-12-07",
            "valid_sessions": 40,
            "validity_rule": "both QQQ and NVDA have complete 09:30..10:00 ET bars",
        }:
            raise ValueError("shadow manifest must pin the 40-valid-session window")
        looks = hypothesis.get("test_looks")
        if (
            hypothesis.get("k") != 1
            or type(looks) is not list
            or len(looks) != 1
            or looks[0].get("seq") != 1
        ):
            raise ValueError("the single final shadow look is not registered")
        look = looks[0]
        _validate_look_report(repo_root, look, manifest_hash, 1)
        hashes = manifest.get("hashes", {})
        package_dir = Path(__file__).parent
        for hash_name, filename in _SHADOW_HASH_FILES.items():
            actual_hash = hashlib.sha256(
                (package_dir / filename).read_bytes()
            ).hexdigest()
            if hashes.get(hash_name) != actual_hash:
                raise ValueError(
                    f"shadow manifest code hash does not match this checkout: {hash_name}"
                )
        return RegisteredLook(hypothesis["id"], manifest_hash, 1, {})
    raise ValueError("HK-7245-ORB is not registered")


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


def _canonical_sha256(value: Any) -> str:
    encoded = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _validation_sample_hashes(
    sessions: Sequence[date], symbols: Sequence[str], excluded_sessions: Sequence[date]
) -> dict[str, str]:
    return {
        "orb_replay_sessions_sha256": _canonical_sha256(
            [day.isoformat() for day in sessions]
        ),
        "orb_replay_symbols_sha256": _canonical_sha256(sorted(symbols)),
        "orb_replay_excluded_dates_sha256": _canonical_sha256(
            [day.isoformat() for day in sorted(excluded_sessions)]
        ),
    }


def _default_claim_dir() -> Path:
    return Path.home() / ".local/state/auto_trader/orb_replay/validation-claims"


def _claim_validation_look(registered: RegisteredLook, claim_dir: Path) -> Path:
    """Atomically consume a registered look before any test data is fetched."""
    claim_dir.mkdir(parents=True, exist_ok=True)
    identity = {
        "hypothesis_id": registered.hypothesis_id,
        "manifest_sha256": registered.manifest_sha256,
        "test_look": registered.test_look,
    }
    claim_hash = _canonical_sha256(identity)
    path = claim_dir / f"{claim_hash}.json"
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as exc:
        raise ValueError(
            f"validation look {registered.test_look} for hypothesis "
            f"{registered.hypothesis_id} is already claimed and cannot be replayed"
        ) from exc
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(json.dumps(identity, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    directory_fd = os.open(claim_dir, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
    return path


def _has_report_marker(text: str, key: str, expected: str) -> bool:
    values = []
    for line in text.splitlines():
        normalized = line.strip().lstrip("> ").strip().strip("|").strip()
        name, separator, value = normalized.partition(":")
        name = name.strip().strip("*_`#- ")
        if separator and name.casefold() == key.casefold():
            values.append(value.strip().strip("*_` |"))
    return len(values) == 1 and values[0].casefold() == expected.casefold()


def _validate_look_report(
    repo_root: Path,
    look: Mapping[str, Any],
    manifest_sha256: str,
    test_look: int,
) -> None:
    relative_report = look["report"]
    report_path = (repo_root / relative_report).resolve()
    try:
        report_path.relative_to(repo_root.resolve())
    except ValueError as exc:
        raise ValueError(
            "registered report path must stay inside the repository"
        ) from exc
    try:
        content = report_path.read_bytes()
    except OSError as exc:
        raise ValueError(
            f"registered test-look report is unreadable: {relative_report}"
        ) from exc
    digest = hashlib.sha256(content).hexdigest()
    if digest != look["report_sha256"]:
        raise ValueError(
            f"registered test-look report digest mismatch: {relative_report}; "
            f"registry={look['report_sha256']} file={digest}"
        )
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(
            f"registered test-look report is not UTF-8: {relative_report}"
        ) from exc
    if not _has_report_marker(text, "Experiment-Manifest-Sha256", manifest_sha256):
        raise ValueError(
            f"registered report must contain exactly one Experiment-Manifest-Sha256: "
            f"{manifest_sha256} marker: {relative_report}"
        )
    if not _has_report_marker(text, "Experiment-Test-Look", "yes"):
        raise ValueError(
            f"registered report must contain exactly one Experiment-Test-Look: yes "
            f"marker for look {test_look}: {relative_report}"
        )


def _require_registered_look(
    registry_path: Path, repo_root: Path, test_look: int
) -> RegisteredLook:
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
    missing_look: tuple[str, str] | None = None
    report_error: ValueError | None = None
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
        hypothesis_id = hypothesis.get("id")
        if not isinstance(hypothesis_id, str):
            continue
        sample_hashes = {key: hashes.get(key) for key in _SAMPLE_HASH_KEYS}
        looks = hypothesis.get("test_looks")
        if (
            type(looks) is list
            and type(hypothesis.get("k")) is int
            and hypothesis["k"] == len(looks)
        ):
            matching_look = next(
                (
                    look
                    for look in looks
                    if (
                        type(look) is dict
                        and type(look.get("seq")) is int
                        and look.get("seq") == test_look
                        and look.get("manifest_sha256") == manifest_hash
                        and isinstance(look.get("at"), str)
                        and isinstance(look.get("report"), str)
                        and isinstance(look.get("report_sha256"), str)
                        and len(look["report_sha256"]) == 64
                        and all(
                            char in "0123456789abcdef" for char in look["report_sha256"]
                        )
                    )
                ),
                None,
            )
            if matching_look is None:
                missing_look = (hypothesis_id, manifest_hash)
                continue
            try:
                _validate_look_report(
                    repo_root, matching_look, manifest_hash, test_look
                )
            except ValueError as exc:
                report_error = exc
                continue
            return RegisteredLook(
                hypothesis_id=hypothesis_id,
                manifest_sha256=manifest_hash,
                test_look=test_look,
                sample_hashes=sample_hashes,
            )
        else:
            missing_look = (hypothesis_id, manifest_hash)
            continue
    if report_error is not None:
        raise report_error
    if missing_look is not None:
        hypothesis_id, manifest_hash = missing_look
        raise ValueError(
            f"validation look {test_look} is not registered for hypothesis "
            f"{hypothesis_id} and rule {rule_hash}; edit {registry_path}: append "
            f"{{seq: {test_look}, at: YYYY-MM-DD, manifest_sha256: {manifest_hash}, "
            "report: research/experiments/reports/<report>.md, "
            "report_sha256: <64-hex>}, then set k=len(test_looks) before opening validation"
        )
    raise ValueError(
        f"no registered experiment matches ORB rule sha256 {rule_hash}; register a "
        f"manifest containing hashes.orb_replay_rule_sha256={rule_hash}, then edit "
        f"{registry_path} with a hypothesis whose manifest hash also pins "
        "orb_replay_sessions_sha256, orb_replay_symbols_sha256 and "
        "orb_replay_excluded_dates_sha256 for this exact sample, whose manifest_sha256 is "
        "that manifest's "
        "canonical SHA-256 and append this complete test_looks record before opening: "
        f"{{seq: {test_look}, at: YYYY-MM-DD, manifest_sha256: <manifest-sha256>, "
        "report: research/experiments/reports/<report>.md, "
        "report_sha256: <sha256-of-report>}; set k=len(test_looks)"
    )


def main(argv: Sequence[str] | None = None) -> int:
    return run(argv)


if __name__ == "__main__":
    raise SystemExit(main())
