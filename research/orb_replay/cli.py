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
from datetime import date, datetime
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
    load_credentials,
)
from .rules import ET, Bar, replay_symbol
from .sessions import CONFIRMATORY_START, PERIODS, xnys_sessions

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SYMBOLS = ("NVDA", "QQQ")
_SAMPLE_HASH_KEYS = (
    "orb_replay_sessions_sha256",
    "orb_replay_symbols_sha256",
    "orb_replay_excluded_dates_sha256",
)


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
    parser.add_argument(
        "--period", choices=sorted((*PERIODS, "confirmatory")), required=True
    )
    parser.add_argument(
        "--open-validation",
        action="store_true",
        help="required for --period validation; records a marker so a second run is visible",
    )
    parser.add_argument(
        "--open-confirmatory",
        action="store_true",
        help="required to open a registered prospective confirmatory look",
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
    if args.period == "confirmatory":
        current_date = today or datetime.now(ET).date()
        if current_date < CONFIRMATORY_START:
            print(
                f"confirmatory refuses to read dates before the prospective seal starts "
                f"{CONFIRMATORY_START.isoformat()} ET",
                file=sys.stderr,
            )
            return 2
        if not args.open_confirmatory:
            print(
                "confirmatory refuses to run without --open-confirmatory",
                file=sys.stderr,
            )
            return 2
        if args.exclude_dates is not None:
            print(
                "confirmatory sample dates are sealed and cannot be excluded",
                file=sys.stderr,
            )
            return 2
    elif args.open_confirmatory:
        print(
            "--open-confirmatory is only valid with --period confirmatory",
            file=sys.stderr,
        )
        return 2
    if args.period == "validation" and not args.open_validation:
        print("validation refuses to run without --open-validation", file=sys.stderr)
        return 2
    registered_look: RegisteredLook | None = None
    if args.period in {"validation", "confirmatory"}:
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
    if args.period == "confirmatory":
        try:
            selected_registry = (
                registry_path or repo_root / "research/experiments/registry.json"
            )
            start, end = _confirmatory_period(selected_registry, repo_root)
        except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 2
    else:
        start, end = PERIODS[args.period]
    sealed_sessions = xnys_sessions(start, end)
    if not sealed_sessions:
        print("refused: the period has no XNYS sessions", file=sys.stderr)
        return 2
    exploration_sessions = sorted(set(sealed_sessions) & excluded_dates)
    if args.period in {"validation", "confirmatory"}:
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

    if args.period in {"validation", "confirmatory"}:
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

    if args.period in {"validation", "confirmatory"}:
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


def _confirmatory_period(registry_path: Path, repo_root: Path) -> tuple[date, date]:
    """Read the fixed seal range from a sealed HK-7245 manifest."""
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    for hypothesis in registry.get("hypotheses", []):
        if type(hypothesis) is not dict or hypothesis.get("id") != "HK-7245-ORB":
            continue
        relative_manifest = hypothesis.get("manifest")
        if not isinstance(relative_manifest, str):
            break
        manifest_path = (repo_root / relative_manifest).resolve()
        try:
            manifest_path.relative_to(repo_root.resolve())
        except ValueError as exc:
            raise ValueError(
                "confirmatory manifest must stay inside the repository"
            ) from exc
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("status") != "sealed":
            raise ValueError("confirmatory period is not sealed")
        period = manifest.get("splits", {}).get("test", {}).get("period")
        if (
            type(period) is not list
            or len(period) != 2
            or not all(isinstance(value, str) for value in period)
        ):
            raise ValueError("sealed confirmatory manifest must pin a two-date period")
        start, end = date.fromisoformat(period[0]), date.fromisoformat(period[1])
        if start != CONFIRMATORY_START or end < start:
            raise ValueError(
                "confirmatory manifest must start on the registered seal date"
            )
        return start, end
    raise ValueError("HK-7245-ORB is not registered")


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
