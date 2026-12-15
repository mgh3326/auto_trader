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

Capture health (hk 8384): the window must contain at least one HTTP 200 line
(a 403 feed captured for days must not look green), and during KST 08:00–20:00
the newest usable 200 line must be no older than ``--max-ok-age`` (default
2h). Rows from good lines are still inserted before that verdict is reported.

Exit codes: 0 all dates ok, 1 any date failed or any write failed,
2 bad input, 3 capture unhealthy (rows may still have been inserted).
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import gzip
import hashlib
import json
import logging
import os
import re
import sys
import zlib
from decimal import Decimal
from pathlib import Path
from typing import Any

from app.services.toss_ai_signals.parsing import (
    SOURCE,
    build_signal,
    parse_capture_line,
    parse_timestamp,
)

logger = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2
EXIT_CAPTURE_UNHEALTHY = 3

CAPTURE_DIR = Path("/var/lib/at-capture/toss-ai")
FILE_NAMES = ("signals.jsonl", "signals.jsonl.gz")
# A detail-only trace is held this long so a feed line captured in a later tick
# can join it before the insert-only row is frozen (the DAG ticks every 15 min).
DETAIL_FEED_GRACE = dt.timedelta(minutes=60)
DEFAULT_MAX_OK_AGE = "2h"
KST = dt.timezone(dt.timedelta(hours=9))
# The staleness rule applies only inside this KST window (start inclusive, end
# exclusive); outside it a stale last 200 line is not a health failure.
HEALTH_WINDOW_START_HOUR = 8
HEALTH_WINDOW_END_HOUR = 20

_DURATION = re.compile(r"([1-9][0-9]*)([hm])")


def _parse_max_ok_age(raw: str) -> dt.timedelta:
    match = _DURATION.fullmatch(raw.strip())
    if match is None:
        raise argparse.ArgumentTypeError("--max-ok-age must look like 90m or 2h")
    amount = int(match.group(1))
    if match.group(2) == "h":
        return dt.timedelta(hours=amount)
    return dt.timedelta(minutes=amount)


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
    parser.add_argument(
        "--state-file",
        help=(
            "워터마크 JSON 경로 (기본값: <capture-dir sibling>-state/"
            "load_toss_ai_signals.json)."
        ),
    )
    parser.add_argument(
        "--max-ok-age",
        type=_parse_max_ok_age,
        default=DEFAULT_MAX_OK_AGE,
        help="Newest usable HTTP 200 line may be at most this old during KST "
        "08:00-20:00 (e.g. 90m, 2h; default 2h).",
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


def _status_key(line: Any) -> str:
    """Label a line by its HTTP status for the health counts (never raises)."""
    if not isinstance(line, dict):
        return "unparseable"
    if "status" not in line:
        return "missing"
    return str(line["status"])


def _is_http_200(line: dict[str, Any]) -> bool:
    return line.get("status") in (200, "200")


def _count_status(day_summary: dict[str, Any], key: str) -> None:
    counts = day_summary["http_status_counts"]
    counts[key] = counts.get(key, 0) + 1


def _newest(
    current: dt.datetime | None, candidate: dt.datetime | None
) -> dt.datetime | None:
    if candidate is None:
        return current
    if current is None or candidate > current:
        return candidate
    return current


def _scan_day(capture_dir: Path, day: dt.date) -> tuple[dict[str, Any], list[Any]]:
    """Read one capture day; returns its summary and the parsed parts in order.

    Besides the parse counts, the summary records every line's HTTP status
    (``http_status_counts``), how many lines were HTTP 200 (``http_200_lines``),
    and the newest usable HTTP 200 line's receipt (``last_ok_received_at``): a
    200 line that the loader would skip as an error response is not usable.
    """
    day_dir = capture_dir / day.isoformat()
    day_summary: dict[str, Any] = {
        "lines": 0,
        "parsed": 0,
        "skipped": 0,
        "files": [],
        "http_status_counts": {},
        "http_200_lines": 0,
        "last_ok_received_at": None,
    }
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
                    _count_status(day_summary, "unparseable")
                    continue
                _count_status(day_summary, _status_key(line))
                if not isinstance(line, dict):
                    day_summary["skipped"] += 1
                    continue
                skipped_line = _is_skipped_line(line)
                if _is_http_200(line):
                    day_summary["http_200_lines"] += 1
                    if not skipped_line:
                        received = parse_timestamp(line.get("received_at"))
                        day_summary["last_ok_received_at"] = _newest(
                            day_summary["last_ok_received_at"], received
                        )
                if skipped_line:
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


def _state_default_path(capture_dir: Path) -> Path:
    return (
        capture_dir.parent / f"{capture_dir.name}-state" / "load_toss_ai_signals.json"
    )


def _json_default(value: Any) -> Any:
    if isinstance(value, (dt.datetime, dt.date)):
        return {
            "$type": "datetime" if isinstance(value, dt.datetime) else "date",
            "value": value.isoformat(),
        }
    if isinstance(value, Decimal):
        return {"$type": "decimal", "value": str(value)}
    raise TypeError(f"unsupported state value: {type(value).__name__}")


def _json_object_hook(value: dict[str, Any]) -> Any:
    if set(value) == {"$type", "value"}:
        if value["$type"] == "datetime":
            return dt.datetime.fromisoformat(value["value"])
        if value["$type"] == "date":
            return dt.date.fromisoformat(value["value"])
        if value["$type"] == "decimal":
            return Decimal(value["value"])
    return value


def _state_part(value: dict[str, Any], *, decode: bool = False) -> dict[str, Any]:
    """JSON-safe representation of parsed parts; receipt is the only typed value."""
    part = dict(value)
    if decode:
        part["received_at"] = dt.datetime.fromisoformat(part["received_at"])
    else:
        part["received_at"] = part["received_at"].isoformat()
    return part


def _incremental_file(
    path: Path, previous: dict[str, Any] | None
) -> tuple[dict[str, Any], list[dict[str, Any]], bool, Exception | None]:
    """Read only complete appended JSONL lines, or fully read a changed file."""
    stat = path.stat()
    identity = {"inode": stat.st_ino, "size": stat.st_size}
    compressed = path.suffix == ".gz"
    digest: str | None = None
    if compressed:
        checksum = hashlib.sha256()
        with path.open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                checksum.update(chunk)
        digest = checksum.hexdigest()
        if (
            previous is not None
            and previous.get("inode") == stat.st_ino
            and previous.get("size") == stat.st_size
            and previous.get("sha256") == digest
        ):
            return previous, [], False, None
    full_read = (
        compressed
        or previous is None
        or previous.get("inode") != stat.st_ino
        or stat.st_size < int(previous.get("size", 0))
    )
    offset = 0 if full_read else int(previous.get("offset", 0))
    stats = {
        "lines": 0,
        "parsed": 0,
        "skipped": 0,
        "http_status_counts": {},
        "http_200_lines": 0,
        "last_ok_received_at": None,
    }
    parts: list[dict[str, Any]] = []
    if compressed:
        stream = gzip.open(path, "rb")
        raw_lines = stream
    else:
        handle = path.open("rb")
        handle.seek(offset)
        raw_lines = handle
    complete_end = offset
    cursor = offset
    read_error: Exception | None = None
    try:
        for raw in raw_lines:
            end = cursor + len(raw)
            if not raw.endswith(b"\n"):
                break
            cursor = end
            text = raw.strip().decode("utf-8")
            if not text:
                complete_end = cursor
                continue
            stats["lines"] += 1
            try:
                line = json.loads(text)
            except ValueError:
                stats["skipped"] += 1
                _count_status(stats, "unparseable")
                complete_end = cursor
                continue
            _count_status(stats, _status_key(line))
            if not isinstance(line, dict):
                stats["skipped"] += 1
                complete_end = cursor
                continue
            skipped_line = _is_skipped_line(line)
            if _is_http_200(line):
                stats["http_200_lines"] += 1
                if not skipped_line:
                    received = parse_timestamp(line.get("received_at"))
                    stats["last_ok_received_at"] = _newest(
                        stats["last_ok_received_at"], received
                    )
            if skipped_line:
                stats["skipped"] += 1
                complete_end = cursor
                continue
            parsed = parse_capture_line(line)
            if (
                not isinstance(parsed["received_at"], dt.datetime)
                or not parsed["signals"]
            ):
                stats["skipped"] += 1
                complete_end = cursor
                continue
            stats["parsed"] += len(parsed["signals"])
            parts.extend(parsed["signals"])
            complete_end = cursor
    except (OSError, EOFError, UnicodeError, zlib.error) as exc:
        read_error = exc
    finally:
        raw_lines.close()
    # For gzip the compressed byte size is the only stable cursor; gzip files are
    # deliberately decoded in full on every run.
    if compressed:
        complete_end = stat.st_size
    prior_stats = {} if full_read else previous.get("stats", {})
    cumulative = {
        "lines": int(prior_stats.get("lines", 0)) + stats["lines"],
        "parsed": int(prior_stats.get("parsed", 0)) + stats["parsed"],
        "skipped": int(prior_stats.get("skipped", 0)) + stats["skipped"],
        "http_status_counts": dict(prior_stats.get("http_status_counts", {})),
        "http_200_lines": int(prior_stats.get("http_200_lines", 0))
        + stats["http_200_lines"],
        "last_ok_received_at": prior_stats.get("last_ok_received_at"),
    }
    for key, count in stats["http_status_counts"].items():
        cumulative["http_status_counts"][key] = (
            cumulative["http_status_counts"].get(key, 0) + count
        )
    if stats["last_ok_received_at"] is not None:
        prior = cumulative["last_ok_received_at"]
        cumulative["last_ok_received_at"] = _newest(
            dt.datetime.fromisoformat(prior) if isinstance(prior, str) else prior,
            stats["last_ok_received_at"],
        )
    record = {
        "path": str(path),
        **identity,
        "offset": complete_end,
        **({"sha256": digest} if digest is not None else {}),
        "stats": {
            **cumulative,
            "last_ok_received_at": (
                cumulative["last_ok_received_at"].isoformat()
                if isinstance(cumulative["last_ok_received_at"], dt.datetime)
                else cumulative["last_ok_received_at"]
            ),
        },
    }
    return record, parts, full_read, read_error


def _load_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"version": 1, "files": {}, "deferred_parts": [], "ready": {}}
    value = json.loads(path.read_text(encoding="utf-8"), object_hook=_json_object_hook)
    if (
        not isinstance(value, dict)
        or value.get("version") != 1
        or not isinstance(value.get("files"), dict)
        or not isinstance(value.get("deferred_parts"), list)
        or not isinstance(value.get("ready"), dict)
        or not isinstance(value["ready"].get("signals"), list)
        or not isinstance(value["ready"].get("news"), list)
        or not all(isinstance(row, dict) for row in value["ready"]["signals"])
        or not all(isinstance(row, dict) for row in value["ready"]["news"])
    ):
        raise ValueError("unsupported_state_version")
    for key, record in value["files"].items():
        stats = record.get("stats") if isinstance(record, dict) else None
        if (
            not isinstance(key, str)
            or not isinstance(record, dict)
            or not all(
                isinstance(record.get(field), int)
                for field in ("inode", "size", "offset")
            )
            or not isinstance(stats, dict)
            or not all(
                isinstance(stats.get(field), int)
                for field in ("lines", "parsed", "skipped", "http_200_lines")
            )
            or not isinstance(stats.get("http_status_counts"), dict)
            or not all(
                isinstance(count, int) for count in stats["http_status_counts"].values()
            )
            or (
                stats.get("last_ok_received_at") is not None
                and not isinstance(stats.get("last_ok_received_at"), str)
            )
        ):
            raise ValueError("invalid_file_watermark")
    for part in value["deferred_parts"]:
        if (
            not isinstance(part, dict)
            or not isinstance(part.get("_state_path"), str)
            or not isinstance(part.get("received_at"), str)
        ):
            raise ValueError("invalid_deferred_part")
        try:
            dt.datetime.fromisoformat(part["received_at"])
        except ValueError as exc:
            raise ValueError("invalid_deferred_part") from exc
    return value


def _save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(state, ensure_ascii=False, default=_json_default), encoding="utf-8"
    )
    os.replace(temporary, path)


def _scan_day_incremental(
    capture_dir: Path,
    day: dt.date,
    file_state: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]], set[str]]:
    day_dir = capture_dir / day.isoformat()
    day_summary: dict[str, Any] = {
        "lines": 0,
        "parsed": 0,
        "skipped": 0,
        "files": [],
        "http_status_counts": {},
        "http_200_lines": 0,
        "last_ok_received_at": None,
    }
    parts: list[dict[str, Any]] = []
    reset_paths: set[str] = set()
    try:
        paths = [day_dir / name for name in FILE_NAMES if (day_dir / name).is_file()]
        if not paths:
            day_summary["error"] = "no_capture_file"
            return day_summary, parts, reset_paths
        for path in paths:
            key = str(path)
            day_summary["files"].append(path.name)
            record, new_parts, full_read, read_error = _incremental_file(
                path, file_state.get(key)
            )
            file_state[key] = record
            if full_read:
                reset_paths.add(key)
            for part in new_parts:
                parts.append({**part, "_state_path": key})
            file_stats = record["stats"]
            day_summary["lines"] += file_stats["lines"]
            day_summary["parsed"] += file_stats["parsed"]
            day_summary["skipped"] += file_stats["skipped"]
            day_summary["http_200_lines"] += file_stats["http_200_lines"]
            for status, count in file_stats["http_status_counts"].items():
                day_summary["http_status_counts"][status] = (
                    day_summary["http_status_counts"].get(status, 0) + count
                )
            last_ok = file_stats["last_ok_received_at"]
            if last_ok is not None:
                day_summary["last_ok_received_at"] = _newest(
                    day_summary["last_ok_received_at"],
                    dt.datetime.fromisoformat(last_ok),
                )
            if read_error is not None:
                day_summary["error"] = type(read_error).__name__
    except (OSError, EOFError, UnicodeError, zlib.error, ValueError) as exc:
        day_summary["error"] = type(exc).__name__
    return day_summary, parts, reset_paths


def load_dates(
    capture_dir: Path,
    from_date: dt.date,
    to_date: dt.date,
    *,
    now: dt.datetime | None = None,
    detail_grace: dt.timedelta = DETAIL_FEED_GRACE,
    max_ok_age: dt.timedelta = dt.timedelta(hours=2),
    state_file: Path | None = None,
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
    state = None
    reset_paths: set[str] = set()
    all_new_parts: list[dict[str, Any]] = []
    if state_file is not None:
        try:
            state = _load_state(state_file)
        except (OSError, ValueError, json.JSONDecodeError):
            # A missing/corrupt state is equivalent to a fresh state: full reads
            # restore the source-of-truth behavior without skipping capture data.
            state = {"version": 1, "files": {}, "deferred_parts": [], "ready": {}}
    merged: dict[str, Any] = {}
    pending: list[dict[str, Any]] = []
    summary: dict[str, Any] = {"dates": {}, "source": SOURCE}
    failed = False
    # Health counts: the window's own lines decide "no HTTP 200 at all"; the
    # newest usable 200 line may come from the window or the context day.
    window_counts: dict[str, int] = {}
    window_lines = 0
    window_skipped = 0
    window_http_200 = 0
    last_ok: dt.datetime | None = None
    context_day = from_date - dt.timedelta(days=1)
    if state is None:
        context_summary, context_parts = _scan_day(capture_dir, context_day)
    else:
        context_summary, context_parts, reset = _scan_day_incremental(
            capture_dir, context_day, state["files"]
        )
        reset_paths.update(reset)
        all_new_parts.extend(context_parts)
    context_error = context_summary.get("error")
    if context_error != "no_capture_file":
        failed = context_error is not None
        for part in context_parts:
            if state is None:
                _merge_parts(merged, pending, part)
        last_ok = _newest(last_ok, context_summary["last_ok_received_at"])
        summary["context"] = {
            **context_summary,
            "date": context_day.isoformat(),
            # Context may be absent, but a partial read blocks the whole write.
            "required": False,
        }
    day = from_date
    while day <= to_date:
        if state is None:
            day_summary, day_parts = _scan_day(capture_dir, day)
        else:
            day_summary, day_parts, reset = _scan_day_incremental(
                capture_dir, day, state["files"]
            )
            reset_paths.update(reset)
            all_new_parts.extend(day_parts)
        if day_summary.get("error"):
            failed = True
        for part in day_parts:
            if state is None:
                _merge_parts(merged, pending, part)
        summary["dates"][day.isoformat()] = day_summary
        window_lines += day_summary["lines"]
        window_skipped += day_summary["skipped"]
        window_http_200 += day_summary["http_200_lines"]
        for key, count in day_summary["http_status_counts"].items():
            window_counts[key] = window_counts.get(key, 0) + count
        last_ok = _newest(last_ok, day_summary["last_ok_received_at"])
        day += dt.timedelta(days=1)
    if state is not None:
        selected_days = {context_day}
        selected_days.update(
            from_date + dt.timedelta(days=i)
            for i in range((to_date - from_date).days + 1)
        )
        selected_paths = {
            key
            for key in state["files"]
            if Path(key).parent.parent == capture_dir
            and Path(key).parent.name in {value.isoformat() for value in selected_days}
            and Path(key).is_file()
        }
        cached_parts = [
            _state_part(item, decode=True)
            for item in state.get("deferred_parts", [])
            if item.get("_state_path") in selected_paths
            and item.get("_state_path") not in reset_paths
        ]
        for part in [*cached_parts, *all_new_parts]:
            _merge_parts(merged, pending, part)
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
    ready = state.get("ready", {}) if state is not None else {}
    signals: list[dict[str, Any]] = list(ready.get("signals", []))
    news: list[dict[str, Any]] = list(ready.get("news", []))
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
    if state is not None:
        # Recompute from cached deferred parts and fresh bytes on the next
        # invocation; keep only traces that have not reached a complete row.
        deferred_ids = {
            trace_id
            for trace_id, entry in merged.items()
            if not entry["has_detail"]
            or (
                entry["feed"] is None
                and now - entry["detail_received_at"] < detail_grace
            )
        }
        deferred_parts: list[dict[str, Any]] = []
        for part in [*cached_parts, *all_new_parts]:
            trace_id = part.get("trace_id")
            signal_id = part.get("signal_id")
            unresolved_signal_id = trace_id is None and signal_id not in by_signal
            if trace_id in deferred_ids or unresolved_signal_id:
                deferred_parts.append(_state_part(part))
        # Preserve previously materialized rows until a successful --commit.
        state["deferred_parts"] = deferred_parts
        state["ready"] = {"signals": signals, "news": news}
        state["files"] = {
            key: record
            for key, record in state["files"].items()
            if key in selected_paths
        }
        result_state = state
    else:
        result_state = None
    summary["signals"] = len(signals)
    summary["news"] = len(news)
    summary["feed_only_deferred"] = feed_only
    summary["detail_without_feed_deferred"] = detail_waiting
    summary["feed_unjoinable"] = unjoinable
    summary["failed"] = failed
    summary["lines"] = window_lines
    summary["skipped"] = window_skipped
    summary["http_status_counts"] = dict(sorted(window_counts.items()))
    summary["http_200_lines"] = window_http_200
    summary["last_ok_received_at"] = last_ok
    summary["capture_health"] = assess_capture_health(
        window_lines=window_lines,
        window_http_200=window_http_200,
        last_ok_at=last_ok,
        now=now,
        max_ok_age=max_ok_age,
    )
    result = {"signals": signals, "news": news, "summary": summary}
    if result_state is not None:
        result["_state"] = result_state
    return result


def assess_capture_health(
    *,
    window_lines: int,
    window_http_200: int,
    last_ok_at: dt.datetime | None,
    now: dt.datetime,
    max_ok_age: dt.timedelta,
) -> dict[str, Any]:
    """Pure health verdict for the capture window (hk 8384).

    Unhealthy when the window has lines but none is HTTP 200, when it has 200
    lines but none is usable, or (inside KST 08:00–20:00 only) when the newest
    usable 200 line is older than ``max_ok_age``. A window with no lines is not
    judged here: a missing capture file is already a read failure.
    """
    kst_now = now.astimezone(KST)
    in_window = HEALTH_WINDOW_START_HOUR <= kst_now.hour < HEALTH_WINDOW_END_HOUR
    reason: str | None = None
    if window_lines > 0 and window_http_200 == 0:
        reason = "no_http_200_lines"
    elif window_http_200 > 0 and last_ok_at is None:
        reason = "no_usable_http_200_lines"
    elif in_window and last_ok_at is not None and now - last_ok_at > max_ok_age:
        reason = "last_ok_stale"
    return {
        "healthy": reason is None,
        "reason": reason,
        "checked_at": now.isoformat(),
        "kst_check_window": in_window,
        "max_ok_age_seconds": int(max_ok_age.total_seconds()),
    }


def _exit_code(summary: dict[str, Any]) -> int:
    if summary["failed"]:
        return EXIT_FAILURE
    if not summary["capture_health"]["healthy"]:
        return EXIT_CAPTURE_UNHEALTHY
    return EXIT_OK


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


async def run(args: argparse.Namespace, *, now: dt.datetime | None = None) -> int:
    from_date = _parse_date(args.from_date)
    to_date = _parse_date(args.to_date)
    if from_date is None or to_date is None:
        return _usage_error("--from-date/--to-date must be YYYY-MM-DD")
    if from_date > to_date:
        return _usage_error("--to-date must not precede --from-date")
    loaded = load_dates(
        Path(args.capture_dir),
        from_date,
        to_date,
        now=now,
        max_ok_age=args.max_ok_age,
        state_file=Path(args.state_file)
        if args.state_file
        else _state_default_path(Path(args.capture_dir)),
    )
    summary = loaded["summary"]
    if args.dry_run:
        if not summary["failed"]:
            try:
                _save_state(
                    Path(args.state_file)
                    if args.state_file
                    else _state_default_path(Path(args.capture_dir)),
                    loaded["_state"],
                )
            except OSError as exc:
                summary["error"] = type(exc).__name__
                print(json.dumps(summary, ensure_ascii=False, default=str))
                return EXIT_FAILURE
        print(json.dumps(summary, ensure_ascii=False, default=str))
        return _exit_code(summary)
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
    # Insert-only store: ``rowcount`` is the rows that were new; every other
    # aggregated row was already present. Both are reported so an all-present
    # rerun is never read as a successful load of new data.
    summary["inserted"] = counts
    summary["already_present"] = {
        "toss_ai_signals": len(loaded["signals"]) - counts["toss_ai_signals"],
        "toss_ai_signal_news": len(loaded["news"]) - counts["toss_ai_signal_news"],
    }
    loaded["_state"]["ready"] = {"signals": [], "news": []}
    try:
        _save_state(
            Path(args.state_file)
            if args.state_file
            else _state_default_path(Path(args.capture_dir)),
            loaded["_state"],
        )
    except OSError as exc:
        summary["error"] = type(exc).__name__
        print(json.dumps(summary, ensure_ascii=False, default=str))
        return EXIT_FAILURE
    print(json.dumps(summary, ensure_ascii=False, default=str))
    return _exit_code(summary)


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(run(parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
