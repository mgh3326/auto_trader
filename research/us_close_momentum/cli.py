"""Fetch and replay the registered 2016–2024 US close-momentum exploration."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime
from datetime import time as day_time
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from research.orb_replay.fetch import (
    FetchError,
    MissingCredentials,
    build_client,
    fetch_session_bars,
    load_credentials,
)
from research.orb_replay.rules import Bar
from research.orb_replay.sessions import xnys_sessions

from .engine import SessionOutcome, evaluate_symbol, summarize

REPO_ROOT = Path(__file__).resolve().parents[2]
MANIFEST_ID = "HK-7323-us-close-momentum"
MANIFEST_PATH = Path("research/experiments/manifests/hk-7323-us-close-momentum.json")
REGISTRY_PATH = Path("research/experiments/registry.json")
SYMBOLS = ("SPY", "QQQ")
EVALUATION_START = date(2016, 1, 4)
EVALUATION_END = date(2024, 12, 31)
CLOSE_START = day_time(15, 0)
CLOSE_END = day_time(16, 0)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m research.us_close_momentum")
    commands = parser.add_subparsers(dest="command", required=True)
    fetch = commands.add_parser("fetch", help="fetch registered Alpaca SIP close bars")
    fetch.add_argument("--start", type=_date_arg, required=True)
    fetch.add_argument("--end", type=_date_arg, required=True)
    fetch.add_argument(
        "--out", type=Path, required=True, help="JSONL path outside the repository"
    )
    fetch.add_argument("--request-pause", type=float, default=0.25)
    run = commands.add_parser(
        "run", help="score an existing JSONL corpus without network access"
    )
    run.add_argument("--bars", type=Path, required=True)
    run.add_argument(
        "--out", type=Path, required=True, help="report path outside the repository"
    )
    return parser


def _date_arg(value: str) -> date:
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("date must be YYYY-MM-DD") from exc
    if parsed.isoformat() != value:
        raise argparse.ArgumentTypeError("date must be YYYY-MM-DD")
    return parsed


def _code_sha256(repo_root: Path) -> str:
    files = [repo_root / "research/orb_replay/fetch.py"]
    files.extend(sorted((repo_root / "research/us_close_momentum").glob("*.py")))
    digest = hashlib.sha256()
    for path in sorted(files):
        digest.update(path.relative_to(repo_root).as_posix().encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _require_registered(repo_root: Path) -> tuple[dict[str, Any], str]:
    registry = json.loads((repo_root / REGISTRY_PATH).read_text(encoding="utf-8"))
    manifest = json.loads((repo_root / MANIFEST_PATH).read_text(encoding="utf-8"))
    entry = next(
        (item for item in registry["hypotheses"] if item["id"] == MANIFEST_ID), None
    )
    if entry is None or entry["manifest"] != MANIFEST_PATH.as_posix():
        raise ValueError("refused: hk7323 manifest is not registered")
    canonical = json.dumps(
        manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    manifest_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    if entry["manifest_sha256"] != manifest_hash:
        raise ValueError("refused: registered hk7323 manifest hash does not match")
    if manifest["hashes"].get("code_sha256") != _code_sha256(repo_root):
        raise ValueError(
            "refused: hk7323 implementation differs from its registered code hash"
        )
    if entry["k"] != len(entry["test_looks"]):
        raise ValueError("refused: hk7323 k does not match test_looks")
    return manifest, manifest_hash


def _assert_outside_repo(path: Path, repo_root: Path) -> Path:
    resolved = path.expanduser().resolve()
    try:
        resolved.relative_to(repo_root.resolve())
    except ValueError:
        return resolved
    raise ValueError("refused: output path must be outside the repository")


def _bar_record(bar: Bar) -> dict[str, str | None]:
    return {
        "start": bar.start.isoformat(),
        "open": str(bar.open),
        "high": str(bar.high),
        "low": str(bar.low),
        "close": str(bar.close),
        "volume": str(bar.volume) if bar.volume is not None else None,
    }


def _read_bars(path: Path) -> tuple[dict[str, dict[date, list[Bar]]], str]:
    digest = hashlib.sha256()
    bars: dict[str, dict[date, list[Bar]]] = {symbol: {} for symbol in SYMBOLS}
    with path.open("rb") as raw:
        header_line = raw.readline()
        digest.update(header_line)
        try:
            header = json.loads(header_line)
            requested_start = date.fromisoformat(header["requested_start"])
            requested_end = date.fromisoformat(header["requested_end"])
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ValueError("invalid or missing bars corpus header") from exc
        if (
            header.get("record_type") != "manifest"
            or header.get("schema") != "us-close-momentum-bars/v1"
            or header.get("symbols") != list(SYMBOLS)
            or header.get("window_start_et") != "15:00"
            or header.get("window_end_et_exclusive") != "16:00"
            or header.get("feed") != "sip"
            or header.get("adjustment") != "raw"
            or requested_start < EVALUATION_START
            or requested_end > EVALUATION_END
            or requested_start > requested_end
        ):
            raise ValueError(
                "refused: bars corpus is outside the registered window or schema"
            )
        for line_number, line in enumerate(raw, 2):
            digest.update(line)
            try:
                row = json.loads(line, parse_float=Decimal)
                symbol = row["symbol"]
                session_date = date.fromisoformat(row["session_date"])
                bar_rows = row["bars"]
                if (
                    symbol not in bars
                    or not requested_start <= session_date <= requested_end
                    or not isinstance(bar_rows, list)
                ):
                    raise ValueError
                parsed = [
                    Bar(
                        start=datetime.fromisoformat(item["start"]),
                        open=Decimal(item["open"]),
                        high=Decimal(item["high"]),
                        low=Decimal(item["low"]),
                        close=Decimal(item["close"]),
                        volume=Decimal(item["volume"])
                        if item["volume"] is not None
                        else None,
                    )
                    for item in bar_rows
                ]
            except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
                raise ValueError(f"invalid bars JSONL at line {line_number}") from exc
            if session_date in bars[symbol]:
                raise ValueError(f"duplicate symbol/session at line {line_number}")
            bars[symbol][session_date] = parsed
    return bars, digest.hexdigest()


def _outcome_json(item: SessionOutcome) -> dict[str, Any]:
    return {
        "date": item.session_date.isoformat(),
        "status": item.status,
        "reason": item.reason,
        "feature_return": str(item.feature_return)
        if item.feature_return is not None
        else None,
        "label_return": str(item.label_return)
        if item.label_return is not None
        else None,
        "large_move": item.large_move,
        "directional_gross_bp": (
            str(item.directional_gross_bp)
            if item.directional_gross_bp is not None
            else None
        ),
        "net_bp_by_cost": {str(cost.cost_bp): str(cost.net_bp) for cost in item.costs},
    }


def _write_report(
    out_path: Path,
    *,
    outcomes: Mapping[str, Sequence[SessionOutcome]],
    bars_sha256: str,
    manifest_sha256: str,
) -> None:
    summaries = {symbol: summarize(rows) for symbol, rows in outcomes.items()}
    paired_dates = set.intersection(
        *(
            {item.session_date for item in rows if item.status != "incomplete"}
            for rows in outcomes.values()
        )
    )
    result = {
        "hypothesis_id": MANIFEST_ID,
        "manifest_sha256": manifest_sha256,
        "test_look": False,
        "bars_sha256": bars_sha256,
        "evaluation_period": [EVALUATION_START.isoformat(), EVALUATION_END.isoformat()],
        "paired_complete_spy_qqq_dates": len(paired_dates),
        "summaries": summaries,
        "sessions": {
            symbol: [_outcome_json(item) for item in rows]
            for symbol, rows in outcomes.items()
        },
    }
    json_path = out_path.with_suffix(".json")
    json_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.exists() or json_path.exists():
        raise FileExistsError("refused: report output already exists")
    report_lines = [
        "# US regular-session close momentum exploration",
        "",
        f"Experiment-Manifest-Sha256: {manifest_sha256}",
        "Experiment-Test-Look: no",
        "",
        f"Bars SHA-256: `{bars_sha256}`",
        "",
        "This descriptive exploration is limited to the survivor-biased AT SPY/QQQ corpus. ",
        "No 2025+ rows were read. B and C remain not evaluated because the registered ",
        "public AUM condition is absent.",
        "",
        "| Symbol | Complete | Non-entry | Incomplete | Cost (bp) | Mean net (bp) | Large-move N | Large-move mean net (bp) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for symbol, summary in summaries.items():
        by_cost = summary["A_price_only"]
        for cost, values in by_cost.items():
            report_lines.append(
                f"| {symbol} | {summary['complete_sessions']} | {summary['non_entry_days']} | "
                f"{summary['incomplete_sessions']} | {cost} | {values['mean_net_bp']} | "
                f"{values['large_move_sessions']} | {values['large_move_mean_net_bp']} |"
            )
        report_lines.extend(
            [
                "",
                f"{symbol} directional hit rate: `{summary['directional_hit_rate']}`.",
                f"{symbol} incomplete reasons: `{summary['incomplete_reasons']}`.",
                "B status: `not_evaluated` (public AUM condition unavailable). ",
                "C status: `not_evaluated` (no B exposure to match).",
            ]
        )
    report_lines.extend(
        [
            "",
            f"Paired complete SPY/QQQ dates: `{len(paired_dates)}`.",
        ]
    )
    report_lines.extend(["", f"Machine-readable results: `{json_path.name}`", ""])
    _write_new_file(out_path, "\n".join(report_lines).encode("utf-8"))
    _write_new_file(
        json_path,
        (json.dumps(result, sort_keys=True, indent=2) + "\n").encode("utf-8"),
    )


def _write_new_file(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)


def _fetch(
    args: argparse.Namespace,
    *,
    environ: Mapping[str, str] | None,
    client_factory: Callable[[], httpx.Client] | None,
    repo_root: Path,
    sleep: Callable[[float], None],
) -> int:
    _manifest, _manifest_hash = _require_registered(repo_root)
    if (
        args.start < EVALUATION_START
        or args.end > EVALUATION_END
        or args.start > args.end
    ):
        raise ValueError("refused: fetch dates must be within 2016-01-04..2024-12-31")
    out_path = _assert_outside_repo(args.out, repo_root)
    if out_path.exists():
        raise ValueError(f"refused: output already exists: {out_path}")
    key_id, secret = load_credentials(environ)
    sessions = xnys_sessions(args.start, args.end)
    if not sessions:
        raise ValueError("refused: requested interval contains no XNYS sessions")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    client = client_factory() if client_factory else build_client()
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{out_path.name}.", suffix=".tmp", dir=out_path.parent
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream, client:
            header = {
                "record_type": "manifest",
                "schema": "us-close-momentum-bars/v1",
                "symbols": list(SYMBOLS),
                "window_start_et": CLOSE_START.strftime("%H:%M"),
                "window_end_et_exclusive": CLOSE_END.strftime("%H:%M"),
                "requested_start": args.start.isoformat(),
                "requested_end": args.end.isoformat(),
                "feed": "sip",
                "adjustment": "raw",
            }
            stream.write(
                json.dumps(header, sort_keys=True, separators=(",", ":")) + "\n"
            )
            for index, session_date in enumerate(sessions):
                if index and args.request_pause > 0:
                    sleep(args.request_pause)
                fetched = fetch_session_bars(
                    client,
                    symbols=SYMBOLS,
                    session_date=session_date,
                    key_id=key_id,
                    secret=secret,
                    start_et=CLOSE_START,
                    end_et=CLOSE_END,
                )
                for symbol in SYMBOLS:
                    record = {
                        "symbol": symbol,
                        "session_date": session_date.isoformat(),
                        "bars": [_bar_record(bar) for bar in fetched.get(symbol, [])],
                    }
                    stream.write(
                        json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
                    )
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temp_path, out_path)
        print(
            f"wrote {out_path} ({len(sessions)} XNYS sessions, {len(SYMBOLS)} symbols)"
        )
        return 0
    finally:
        temp_path.unlink(missing_ok=True)


def _run(args: argparse.Namespace, *, repo_root: Path) -> int:
    _manifest, manifest_hash = _require_registered(repo_root)
    bars_path = _assert_outside_repo(args.bars, repo_root)
    out_path = _assert_outside_repo(args.out, repo_root)
    if out_path.exists() or out_path.with_suffix(".json").exists():
        raise ValueError("refused: report output already exists")
    bars_by_symbol, bars_hash = _read_bars(bars_path)
    sessions = xnys_sessions(EVALUATION_START, EVALUATION_END)
    outcomes = {
        symbol: evaluate_symbol(symbol, sessions, bars_by_symbol[symbol])
        for symbol in SYMBOLS
    }
    _write_report(
        out_path,
        outcomes=outcomes,
        bars_sha256=bars_hash,
        manifest_sha256=manifest_hash,
    )
    print(f"wrote {out_path} and {out_path.with_suffix('.json')}")
    return 0


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    client_factory: Callable[[], httpx.Client] | None = None,
    repo_root: Path = REPO_ROOT,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "fetch":
            return _fetch(
                args,
                environ=environ,
                client_factory=client_factory,
                repo_root=repo_root,
                sleep=sleep,
            )
        return _run(args, repo_root=repo_root)
    except (
        FetchError,
        MissingCredentials,
        OSError,
        ValueError,
        json.JSONDecodeError,
    ) as exc:
        print(f"refused or failed: {exc}", file=sys.stderr)
        return 2
