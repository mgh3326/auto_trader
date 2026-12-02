#!/usr/bin/env python3
"""Load captured Toss AI signals into append-only store (hk 7857).

Manual lever. Reads the capture DAG's pi files
``/var/lib/at-capture/toss-ai/<KST date>/signals.jsonl[.gz]`` for the
requested inclusive KST date range (plus the preceding day as join context),
aggregates one row per traceId and inserts idempotently
(``ON CONFLICT DO NOTHING``): a rerun inserts zero rows.

Only a complete, provable trace is committed. Feed-only traces are reported as
``feed_only_deferred``; a detail-only trace is held for a grace window so a
feed line captured in a later tick can still join it. The row's
``first_received_at`` is the receipt of the detail line that supplied its
values. A run whose file read failed partway commits nothing.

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
import zlib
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
# A detail-only trace is held this long so a feed line captured in a later tick
# can join it before the insert-only row is frozen (the DAG ticks every 15 min).
DETAIL_FEED_GRACE = dt.timedelta(minutes=60)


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


def _is_skipped_line(line: dict[str, Any]) -> bool:
    """A non-200 line, or a line carrying an error, is not capture data.

    The capture writes ``body`` for a success and ``error`` for a failure; an
    error response that happens to carry an object body must not be parsed as a
    detail (it would be frozen by the insert-only store).
    """
    if line.get("status") not in (200, "200", "ok", None):
        return True
    if "error" in line:
        # An error response carrying an object body must not be read as data; an
        # explicit ``error: null`` next to a body is not a failure.
        return line.get("error") is not None or line.get("body") is None
    return False


def _merge_parts(
    merged: dict[str, Any],
    pending: list[dict[str, Any]],
    part: dict[str, Any],
) -> None:
    """Fold one parsed entry into the per-trace merge (pure logic).

    Feed entries without a trace id wait in ``pending`` until a detail entry
    with the same signal id resolves them; entries that never resolve are
    counted, never guessed into a trace. The row's values (and therefore its
    ``first_received_at``) come from the first detail line; feed metadata only
    fills the feed-derived columns.
    """
    if part["trace_id"] is None:
        pending.append(part)
        return
    trace_id = part["trace_id"]
    received = part["received_at"]
    current = merged.get(trace_id)
    if current is None:
        merged[trace_id] = {
            "detail": part["detail"],
            "feed": dict(part["feed"]) if part["feed"] else None,
            "signal_id": part["signal_id"],
            "url_product": part["url_product"],
            "detail_received_at": received if part["has_detail"] else None,
            "has_detail": part["has_detail"],
        }
        return
    if part["has_detail"] and not current["has_detail"]:
        current["detail"] = part["detail"]
        current["detail_received_at"] = received
        current["has_detail"] = True
    incoming = part["feed"]
    if incoming:
        if current["feed"] is None:
            current["feed"] = dict(incoming)
        else:
            for key, value in incoming.items():
                if value is not None and current["feed"].get(key) is None:
                    current["feed"][key] = value
    if part["signal_id"] and not current["signal_id"]:
        current["signal_id"] = part["signal_id"]


def _scan_day(capture_dir: Path, day: dt.date) -> tuple[dict[str, Any], list[Any]]:
    """Read one capture day; returns its summary and the parsed parts in order."""
    day_dir = capture_dir / day.isoformat()
    day_summary: dict[str, Any] = {"lines": 0, "parsed": 0, "skipped": 0, "files": []}
    parts: list[Any] = []
    try:
        paths = [day_dir / name for name in FILE_NAMES if (day_dir / name).is_file()]
        if not paths:
            day_summary["error"] = "no_capture_file"
            return day_summary, parts
        for path in paths:
            day_summary["files"].append(path.name)
            for raw in _iter_lines(path):
                day_summary["lines"] += 1
                try:
                    line = json.loads(raw)
                except ValueError:
                    day_summary["skipped"] += 1
                    continue
                if not isinstance(line, dict) or _is_skipped_line(line):
                    day_summary["skipped"] += 1
                    continue
                parsed = parse_capture_line(line)
                if not isinstance(parsed["received_at"], dt.datetime):
                    day_summary["skipped"] += 1
                    continue
                if not parsed["signals"]:
                    day_summary["skipped"] += 1
                    continue
                day_summary["parsed"] += len(parsed["signals"])
                parts.extend(parsed["signals"])
    except (OSError, EOFError, UnicodeError, zlib.error) as exc:
        day_summary["error"] = type(exc).__name__
    return day_summary, parts


def load_dates(
    capture_dir: Path,
    from_date: dt.date,
    to_date: dt.date,
    *,
    now: dt.datetime | None = None,
    detail_grace: dt.timedelta = DETAIL_FEED_GRACE,
) -> dict[str, Any]:
    """Merge the requested KST dates (plus the preceding day as join context).

    The preceding day is read so a capture file pair split across midnight
    (feed at 23:50 on D, detail at 00:05 on D+1) still joins. A missing
    context file is allowed. An unreadable file blocks the write. Only a complete,
    provable trace can be committed: feed-only traces are deferred, and a
    detail-only trace is
    held for ``detail_grace`` after its receipt so a feed line captured in the
    next tick can still join it before the insert-only row is frozen. The
    row's ``first_received_at`` is the receipt of the detail line that supplied
    its values. A late feed can enrich that row before insertion.
    """
    if now is None:
        now = dt.datetime.now(dt.UTC)
    merged: dict[str, Any] = {}
    pending: list[dict[str, Any]] = []
    summary: dict[str, Any] = {"dates": {}, "source": SOURCE}
    failed = False
    context_day = from_date - dt.timedelta(days=1)
    context_summary, context_parts = _scan_day(capture_dir, context_day)
    context_error = context_summary.get("error")
    if context_error != "no_capture_file":
        failed = context_error is not None
        for part in context_parts:
            _merge_parts(merged, pending, part)
        summary["context"] = {
            **context_summary,
            "date": context_day.isoformat(),
            # Context may be absent, but a partial read blocks the whole write.
            "required": False,
        }
    day = from_date
    while day <= to_date:
        day_summary, day_parts = _scan_day(capture_dir, day)
        if day_summary.get("error"):
            failed = True
        for part in day_parts:
            _merge_parts(merged, pending, part)
        summary["dates"][day.isoformat()] = day_summary
        day += dt.timedelta(days=1)
    # Second pass: resolve feed entries that lacked a trace id via the
    # signal ids the detail entries proved, then materialize only complete,
    # provable traces.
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
        _merge_parts(merged, [], {**part, "trace_id": trace_id})
    signals: list[dict[str, Any]] = []
    news: list[dict[str, Any]] = []
    feed_only = 0
    detail_waiting = 0
    for trace_id, entry in merged.items():
        if not entry["has_detail"]:
            feed_only += 1
            continue
        detail_received = entry["detail_received_at"]
        if entry["feed"] is None and now - detail_received < detail_grace:
            detail_waiting += 1
            continue
        built = build_signal(
            trace_id,
            detail_received,
            entry["detail"],
            entry["feed"],
            entry["url_product"],
        )
        if built is None:
            feed_only += 1
            continue
        signal, rows = built
        signals.append(signal)
        news.extend(rows)
    summary["signals"] = len(signals)
    summary["news"] = len(news)
    summary["feed_only_deferred"] = feed_only
    summary["detail_without_feed_deferred"] = detail_waiting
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
    if summary["failed"]:
        # A read that failed partway leaves the merge incomplete (a detail whose
        # feed sits in the unread tail, or the reverse). The next run retries the
        # whole window; never freeze a partial row.
        summary["commit_skipped"] = "read_failed"
        print(json.dumps(summary, ensure_ascii=False, default=str))
        return EXIT_FAILURE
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
