#!/usr/bin/env python3
"""Load captured Toss AI signals into append-only store (hk 7857).

Manual lever. Reads the capture DAG's pi files
``/var/lib/at-capture/toss-ai/<KST date>/signals.jsonl[.gz]`` for the
requested inclusive KST date range, aggregates one row per traceId (earliest
captured ``received_at`` wins as ``first_received_at``) and inserts
idempotently (``ON CONFLICT DO NOTHING``): a rerun inserts zero rows.

Only traces with a detail line are committed; feed-only traces are reported
as deferred so a later run inserts the completed row instead of freezing a
partial one the insert-only triggers could never complete.

Dry-run is the default and never opens a database session; ``--commit``
writes through ``app.services.toss_ai_signals.store`` only.

Exit codes: 0 all dates ok, 1 any date failed or any write failed,
2 bad input.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import gzip
import json
import logging
import sys
from pathlib import Path
from typing import Any

from app.services.toss_ai_signals.parsing import (
    SOURCE,
    build_signal,
    parse_capture_line,
)

logger = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2

CAPTURE_DIR = Path("/var/lib/at-capture/toss-ai")
FILE_NAMES = ("signals.jsonl", "signals.jsonl.gz")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Load captured Toss AI signals for a KST date range."
    )
    parser.add_argument("--from-date", required=True, help="KST start date YYYY-MM-DD.")
    parser.add_argument("--to-date", required=True, help="KST end date YYYY-MM-DD.")
    parser.add_argument(
        "--capture-dir",
        default=str(CAPTURE_DIR),
        help="Capture root holding <KST date>/signals.jsonl[.gz].",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run", action="store_true", help="Parse and report, no writes (default)."
    )
    mode.add_argument("--commit", action="store_true", help="Insert parsed rows.")
    args = parser.parse_args(argv)
    args.dry_run = not args.commit
    return args


def _usage_error(message: str) -> int:
    print(json.dumps({"error": message}, ensure_ascii=False))
    return EXIT_USAGE


def _parse_date(raw: str) -> dt.date | None:
    try:
        return dt.date.fromisoformat(raw.strip())
    except ValueError:
        return None


def _iter_lines(path: Path) -> Any:
    if path.suffix == ".gz":
        handle: Any = gzip.open(path, "rt", encoding="utf-8")
    else:
        handle = path.open("r", encoding="utf-8")
    with handle as stream:
        for raw in stream:
            text = raw.strip()
            if text:
                yield text


def _merge_parts(
    merged: dict[str, Any],
    pending: list[dict[str, Any]],
    part: dict[str, Any],
    received: dt.datetime,
) -> None:
    """Fold one parsed entry into the per-trace merge (pure logic).

    Feed entries without a trace id wait in ``pending`` until a detail entry
    with the same signal id resolves them; entries that never resolve are
    counted, never guessed into a trace.
    """
    if part["trace_id"] is None:
        pending.append(part)
        return
    trace_id = part["trace_id"]
    current = merged.get(trace_id)
    if current is None:
        merged[trace_id] = {
            "detail": part["detail"],
            "feed": part["feed"],
            "signal_id": part["signal_id"],
            "url_product": part["url_product"],
            "received_at": received,
            "has_detail": part["has_detail"],
        }
        return
    previous = dict(current["feed"] or {})
    if part["has_detail"] and not current["has_detail"]:
        current["detail"] = part["detail"]
        current["signal_id"] = part["signal_id"] or current["signal_id"]
        current["has_detail"] = True
    for source in (previous, part["feed"] or {}):
        if current["feed"] is None:
            current["feed"] = dict(source)
        else:
            for key, value in source.items():
                if value is not None and (
                    key not in current["feed"] or current["feed"].get(key) is None
                ):
                    current["feed"][key] = value
    if part["signal_id"] and not current["signal_id"]:
        current["signal_id"] = part["signal_id"]
    if received < current["received_at"]:
        current["received_at"] = received


def load_dates(
    capture_dir: Path, from_date: dt.date, to_date: dt.date
) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    pending: list[dict[str, Any]] = []
    summary: dict[str, Any] = {"dates": {}, "source": SOURCE}
    failed = False
    day = from_date
    while day <= to_date:
        day_dir = capture_dir / day.isoformat()
        day_summary: dict[str, Any] = {
            "lines": 0,
            "parsed": 0,
            "skipped": 0,
            "files": [],
        }
        paths = [day_dir / name for name in FILE_NAMES if (day_dir / name).is_file()]
        if not paths:
            day_summary["error"] = "no_capture_file"
            failed = True
            summary["dates"][day.isoformat()] = day_summary
            day += dt.timedelta(days=1)
            continue
        try:
            for path in paths:
                day_summary["files"].append(path.name)
                for raw in _iter_lines(path):
                    day_summary["lines"] += 1
                    try:
                        line = json.loads(raw)
                    except ValueError:
                        day_summary["skipped"] += 1
                        continue
                    if not isinstance(line, dict):
                        day_summary["skipped"] += 1
                        continue
                    if line.get("status") not in (200, "200", "ok", None) or (
                        "error" in line and line.get("body") is None
                    ):
                        if line.get("body") is None:
                            day_summary["skipped"] += 1
                            continue
                    parsed = parse_capture_line(line)
                    received = parsed["received_at"]
                    if not isinstance(received, dt.datetime):
                        day_summary["skipped"] += 1
                        continue
                    if not parsed["signals"]:
                        day_summary["skipped"] += 1
                        continue
                    for part in parsed["signals"]:
                        _merge_parts(merged, pending, part, received)
                    day_summary["parsed"] += len(parsed["signals"])
        except OSError as exc:
            day_summary["error"] = type(exc).__name__
            failed = True
        summary["dates"][day.isoformat()] = day_summary
        day += dt.timedelta(days=1)
    # Second pass: resolve feed entries that lacked a trace id via the
    # signal ids the detail entries proved, then materialize only traces
    # with a detail. Feed-only traces stay uncommitted so a later run
    # inserts the completed row instead of freezing a partial one.
    by_signal: dict[str, str] = {}
    for trace_id, entry in merged.items():
        if entry["signal_id"]:
            by_signal.setdefault(entry["signal_id"], trace_id)
    unjoinable = 0
    for part in pending:
        trace_id = by_signal.get(part["signal_id"]) if part["signal_id"] else None
        if trace_id is None:
            unjoinable += 1
            continue
        _merge_parts(merged, [], {**part, "trace_id": trace_id}, part["received_at"])
    signals: list[dict[str, Any]] = []
    news: list[dict[str, Any]] = []
    deferred = 0
    for trace_id, entry in merged.items():
        if not entry["has_detail"]:
            deferred += 1
            continue
        built = build_signal(
            trace_id,
            entry["received_at"],
            entry["detail"],
            entry["feed"],
            entry["url_product"],
        )
        if built is None:
            deferred += 1
            continue
        signal, rows = built
        signals.append(signal)
        news.extend(rows)
    summary["signals"] = len(signals)
    summary["news"] = len(news)
    summary["feed_only_deferred"] = deferred
    summary["feed_unjoinable"] = unjoinable
    summary["failed"] = failed
    return {"signals": signals, "news": news, "summary": summary}


async def _commit(
    signals: list[dict[str, Any]], news: list[dict[str, Any]]
) -> dict[str, int]:
    from app.core.db import AsyncSessionLocal
    from app.services.toss_ai_signals.store import insert_signals

    async with AsyncSessionLocal() as session:
        try:
            counts = await insert_signals(session, signals, news)
        except Exception:
            await session.rollback()
            raise
        await session.commit()
        return counts


async def run(args: argparse.Namespace) -> int:
    from_date = _parse_date(args.from_date)
    to_date = _parse_date(args.to_date)
    if from_date is None or to_date is None:
        return _usage_error("--from-date/--to-date must be YYYY-MM-DD")
    if from_date > to_date:
        return _usage_error("--to-date must not precede --from-date")
    loaded = load_dates(Path(args.capture_dir), from_date, to_date)
    summary = loaded["summary"]
    if args.dry_run:
        print(json.dumps(summary, ensure_ascii=False, default=str))
        return EXIT_FAILURE if summary["failed"] else EXIT_OK
    try:
        counts = await _commit(loaded["signals"], loaded["news"])
    except Exception as exc:  # noqa: BLE001 - report the class only
        summary["error"] = type(exc).__name__
        print(json.dumps(summary, ensure_ascii=False, default=str))
        return EXIT_FAILURE
    summary["inserted"] = counts
    print(json.dumps(summary, ensure_ascii=False, default=str))
    return EXIT_FAILURE if summary["failed"] else EXIT_OK


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(run(parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
