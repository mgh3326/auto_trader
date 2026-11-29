"""Read-only coverage and historical score commands for HK-7315."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text

from research.kr_futures_sessions.engine import Bar, SessionScope, score_sessions

REGISTRY = Path("research/experiments/registry.json")
MANIFEST = Path("research/experiments/manifests/hk-7315-futures-day-night.json")
EARLIEST_SAFE_CUTOFF = date(2024, 12, 31)
_COVERAGE_SQL = text(
    "SELECT session_segment, roll_state, count(*) AS bars, "
    "min(time_utc) AS first_bar_utc, max(time_utc) AS last_bar_utc "
    "FROM research.kr_futures_candles_1m "
    "WHERE symbol LIKE 'MF200.%' AND "
    "((session_date <= :through AND session_segment <> 'UNKNOWN') "
    "OR (session_segment = 'UNKNOWN' AND time_utc < :before_utc)) "
    "GROUP BY session_segment, roll_state "
    "ORDER BY session_segment, roll_state"
)
_BARS_SQL = text(
    "SELECT time_utc, symbol, session_date, session_segment, roll_state, "
    "open, high, low, close "
    "FROM research.kr_futures_candles_1m "
    "WHERE session_date >= :from_date AND session_date <= :through "
    "AND symbol = ANY(CAST(:symbols AS text[])) "
    "ORDER BY session_date, symbol, session_segment, time_utc"
)


def _validate_preregistration() -> dict[str, Any]:
    registry = json.loads(REGISTRY.read_text(encoding="utf-8"))
    hypothesis = next(
        (
            row
            for row in registry["hypotheses"]
            if row["id"] == "HK-7315-futures-day-night"
        ),
        None,
    )
    if hypothesis is None or hypothesis["k"] != len(hypothesis["test_looks"]):
        raise ValueError("HK-7315 is not registered with valid k accounting")
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    canonical = json.dumps(
        manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    if digest != hypothesis["manifest_sha256"]:
        raise ValueError("HK-7315 manifest hash does not match registry")
    if manifest["status"] != "sealed":
        raise ValueError("HK-7315 score is disabled until the manifest is sealed")
    if not hypothesis["test_looks"]:
        raise ValueError(
            "HK-7315 has no pre-counted test look; refusing to read score bars"
        )
    latest_look = hypothesis["test_looks"][-1]
    report_path = Path(latest_look["report"])
    if (
        not report_path.is_file()
        or hashlib.sha256(report_path.read_bytes()).hexdigest()
        != latest_look["report_sha256"]
    ):
        raise ValueError("HK-7315 pre-counted test report is absent or changed")
    report_text = report_path.read_text(encoding="utf-8")
    if (
        f"Experiment-Manifest-Sha256: {hypothesis['manifest_sha256']}"
        not in report_text
        or "Experiment-Test-Look: yes" not in report_text
    ):
        raise ValueError("HK-7315 pre-counted report lacks its required look markers")
    return manifest


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    coverage = subparsers.add_parser(
        "coverage", help="read pre-2025 coverage aggregates only"
    )
    coverage.add_argument("--through", type=date.fromisoformat, required=True)
    score = subparsers.add_parser(
        "score", help="score a registered rule on pre-2025 AT bars"
    )
    score.add_argument("--from-date", type=date.fromisoformat, required=True)
    score.add_argument("--through", type=date.fromisoformat, required=True)
    score.add_argument("--symbol", action="append", required=True)
    return parser.parse_args(argv)


async def _read_rows(statement: Any, params: dict[str, Any]) -> list[Any]:
    from app.core.db import engine

    try:
        async with engine.connect() as conn:
            async with conn.begin():
                await conn.execute(
                    text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                )
                await conn.execute(text("SET LOCAL statement_timeout = '8s'"))
                result = await conn.execute(statement, params)
                rows = list(result)
        return rows
    finally:
        await engine.dispose()


def _safe_through(value: date) -> None:
    if value > EARLIEST_SAFE_CUTOFF:
        raise ValueError("sealed 2025+ windows are prohibited by the HK-7315 brief")


async def coverage(through: date) -> dict[str, object]:
    _safe_through(through)
    before_utc = datetime.combine(
        through + timedelta(days=1), time.min, tzinfo=ZoneInfo("Asia/Seoul")
    ).astimezone(UTC)
    rows = await _read_rows(
        _COVERAGE_SQL, {"through": through, "before_utc": before_utc}
    )
    by_segment = {row.session_segment for row in rows}
    result: list[dict[str, object]] = []
    for segment in ("FUT_DAY", "FUT_NIGHT", "UNKNOWN"):
        segment_rows = [row for row in rows if row.session_segment == segment]
        if not segment_rows:
            result.append({"session_segment": segment, "status": "UNKNOWN", "bars": 0})
            continue
        result.append(
            {
                "session_segment": segment,
                "status": "OBSERVED" if segment in by_segment else "UNKNOWN",
                "bars": sum(int(row.bars) for row in segment_rows),
                "first_bar_utc": min(row.first_bar_utc for row in segment_rows),
                "last_bar_utc": max(row.last_bar_utc for row in segment_rows),
                "roll_states": sorted({row.roll_state for row in segment_rows}),
            }
        )
    return {
        "through": through.isoformat(),
        "source": "research.kr_futures_candles_1m",
        "sessions": result,
    }


async def score(
    from_date: date, through: date, symbols: list[str]
) -> dict[str, object]:
    manifest = _validate_preregistration()
    _safe_through(through)
    if from_date > through:
        raise ValueError("from-date must not be after through")
    registered_period = manifest["splits"]["test"]["period"]
    if registered_period != [from_date.isoformat(), through.isoformat()]:
        raise ValueError(
            "requested score dates differ from the sealed, pre-registered test period"
        )
    if not symbols or any(not symbol.startswith("MF200.") for symbol in symbols):
        raise ValueError(
            "symbols must be stored mini KOSPI200 symbols such as MF200.2612"
        )
    rows = await _read_rows(
        _BARS_SQL,
        {"from_date": from_date, "through": through, "symbols": sorted(set(symbols))},
    )
    usable_rows = [
        row
        for row in rows
        if row.session_date is not None
        and row.session_segment in ("FUT_DAY", "FUT_NIGHT")
    ]
    unknown_stored_bars = len(rows) - len(usable_rows)
    bars = [
        Bar(
            time_utc=row.time_utc,
            symbol=row.symbol,
            session_date=row.session_date,
            session_segment=row.session_segment,
            roll_state=row.roll_state,
            open=Decimal(str(row.open)),
            high=Decimal(str(row.high)),
            low=Decimal(str(row.low)),
            close=Decimal(str(row.close)),
        )
        for row in usable_rows
    ]
    dates_symbols = {(bar.session_date, bar.symbol) for bar in bars if bar.session_date}
    scopes = [
        SessionScope(day, symbol, segment)
        for day, symbol in sorted(dates_symbols)
        for segment in ("FUT_DAY", "FUT_NIGHT")
    ]
    results = score_sessions(bars, scopes, cost_per_side_points=None)
    coverage_by_segment = {
        segment: {
            "status": "OBSERVED"
            if any(row.session_segment == segment for row in usable_rows)
            else "UNKNOWN",
            "sessions": sum(row.session_segment == segment for row in results),
            "bars": sum(row.bars for row in results if row.session_segment == segment),
        }
        for segment in ("FUT_DAY", "FUT_NIGHT")
    }
    if not dates_symbols:
        for item in coverage_by_segment.values():
            item["status"] = "UNKNOWN"
    return {
        "from": from_date.isoformat(),
        "through": through.isoformat(),
        "manifest_sha256": next(
            row["manifest_sha256"]
            for row in json.loads(REGISTRY.read_text(encoding="utf-8"))["hypotheses"]
            if row["id"] == "HK-7315-futures-day-night"
        ),
        "cost_status": "pending; net_points intentionally null",
        "carry_study": "not studied unless same-time front/next bars and measured roll cost are supplied",
        "session_coverage": coverage_by_segment,
        "stored_unknown_or_undated_bars": unknown_stored_bars,
        "sessions": [row.as_dict() for row in results],
    }


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        if args.command == "coverage":
            result = asyncio.run(coverage(args.through))
        else:
            result = asyncio.run(score(args.from_date, args.through, args.symbol))
    except Exception as exc:  # noqa: BLE001 - CLI reports closed error classes only
        print(json.dumps({"status": "unavailable", "error_class": type(exc).__name__}))
        return 1
    print(json.dumps(result, default=str, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
