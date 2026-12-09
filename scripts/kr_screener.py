"""Run or compare KR screener presets using stored AT data."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
from dataclasses import asdict
from datetime import UTC, date, datetime
from pathlib import Path

from sqlalchemy import text

from app.core.symbol import KR_SHORT_CODE
from app.services.kr_screener.catalog import PRESETS
from app.services.kr_screener.evaluation import (
    compare_full_set,
    compare_top10,
    evaluate,
)
from app.services.kr_screener.grades import DEFINITION_VERSION
from app.services.kr_screener.inputs import load_inputs, session_cutoff
from app.services.kr_screener.store import persist, persist_grades

_TICKER = re.compile(r"A?([0-9][0-9A-Z]{5})")


def read_quantus_top10(
    path: Path, preset: str, override_date: date | None
) -> tuple[date, tuple[str, ...]]:
    capture = json.loads(path.read_text(encoding="utf-8"))

    if not isinstance(capture, dict) or capture.get("country") != "KR":
        raise ValueError("comparison capture must be a KR screener response")
    if capture.get("page") != 1:
        raise ValueError("comparison capture must be the first result page")
    captured_preset = capture.get("_preset")
    if captured_preset is not None and (
        not isinstance(captured_preset, dict) or captured_preset.get("id") != preset
    ):
        raise ValueError("comparison capture names another preset")

    raw_day = capture.get("session_date")
    day = date.fromisoformat(raw_day) if isinstance(raw_day, str) else None
    if override_date is not None and day is not None and override_date != day:
        raise ValueError("--date does not match the comparison session")
    day = day or override_date
    if day is None:
        raise ValueError("comparison capture has no session date; supply --date")
    rows = capture.get("stocks")
    if not isinstance(rows, list) or not rows:
        raise ValueError("comparison capture must contain ordered stocks")

    symbols = []
    for row in rows[:10]:
        symbol = row.get("ticker") if isinstance(row, dict) else None
        match = _TICKER.fullmatch(symbol) if isinstance(symbol, str) else None
        row_country = row.get("country") if isinstance(row, dict) else None
        if match is None or row_country not in (None, "KR", "Korea"):
            raise ValueError("comparison row is missing a valid KR ticker")
        symbols.append(match[1])
    if len(set(symbols)) != len(symbols):
        raise ValueError("comparison rows contain duplicate tickers")
    return day, tuple(symbols)


def read_toss_full_set(path: Path, preset: str) -> tuple[str, ...]:
    capture = json.loads(path.read_text(encoding="utf-8"))
    capture_id = preset.removeprefix("toss_")
    data = capture.get(capture_id) if isinstance(capture, dict) else None
    if (
        not isinstance(data, dict)
        or data.get("nat") != "kr"
        or data.get("pid") != capture_id
    ):
        raise ValueError("comparison capture must contain the selected KR Toss preset")
    rows = data.get("rows")
    total = data.get("total")
    if not isinstance(rows, list) or type(total) is not int or len(rows) != total:
        raise ValueError("Toss comparison requires the complete result set")

    symbols = []
    for row in rows:
        code = row[0] if isinstance(row, list) and row else None
        if (
            not isinstance(code, str)
            or not code.startswith("A")
            or not KR_SHORT_CODE.fullmatch(code[1:])
        ):
            raise ValueError("Toss comparison row is missing a valid KR stockCode")
        symbols.append(code[1:])
    if len(set(symbols)) != total:
        raise ValueError("Toss comparison rows contain duplicate stockCodes")
    return tuple(symbols)


def _parse(
    argv: list[str] | None,
) -> tuple[argparse.ArgumentParser, argparse.Namespace]:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", help="evaluate KR presets")
    selection = run.add_mutually_exclusive_group(required=True)
    selection.add_argument("--preset", choices=PRESETS)
    selection.add_argument("--all", action="store_true")
    run.add_argument("--date", required=True, type=date.fromisoformat)
    run.add_argument("--commit", action="store_true")

    compare = commands.add_parser("compare", help="compare a KR preset with a capture")
    compare.add_argument("--preset", choices=PRESETS, required=True)
    reference = compare.add_mutually_exclusive_group(required=True)
    reference.add_argument("--quantus", type=Path)
    reference.add_argument("--toss", type=Path)
    compare.add_argument("--date", type=date.fromisoformat)
    grades = commands.add_parser("grades", help="compute KR grade rows")
    grades.add_argument("--date", required=True, type=date.fromisoformat)
    grades.add_argument("--commit", action="store_true")
    for command in (run, compare, grades):
        command.add_argument("--cutoff", type=datetime.fromisoformat)
    return parser, parser.parse_args(argv)


async def _run_grades(day: date, cutoff: datetime, *, write: bool) -> dict:
    from app.core.db import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        await db.execute(
            text(
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"
                + ("" if write else " READ ONLY")
            )
        )
        inputs = await load_inputs(db, day, cutoff, (), grades=True)
        computed_at = datetime.now(UTC)
        run_id = None
        if write and inputs.grades:
            run_id = await persist_grades(db, inputs, computed_at=computed_at)
            await db.commit()
    return {
        "mode": "committed" if run_id else "refused" if write else "dry_run",
        "run_id": run_id,
        "definition_version": DEFINITION_VERSION,
        "session_date": day,
        "cutoff": cutoff,
        "computed_at": computed_at,
        "input_basis": inputs.basis,
        "unavailable_reason": inputs.unavailable_reason,
        "rows": [asdict(row) for row in inputs.grades],
    }


async def _run(
    args: argparse.Namespace,
    day: date,
    cutoff: datetime,
    reference: tuple[str, ...] | None,
) -> dict:
    from app.core.db import AsyncSessionLocal

    write = args.command == "run" and args.commit
    presets = (PRESETS[args.preset],) if args.preset else tuple(PRESETS.values())
    async with AsyncSessionLocal() as db:
        await db.execute(
            text(
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"
                + ("" if write else " READ ONLY")
            )
        )
        inputs = await load_inputs(db, day, cutoff, presets)
        computed_at = datetime.now(UTC)
        publish = write and inputs.unavailable_reason is None
        runs = []
        for preset in presets:
            evaluation = evaluate(
                preset, inputs.universe, unavailable_reason=inputs.unavailable_reason
            )
            run = evaluation.summary()
            if publish:
                run["run_id"] = await persist(
                    db, inputs, evaluation, computed_at=computed_at
                )
            if reference is not None:
                compare = (
                    compare_full_set if preset.family == "toss_v1" else compare_top10
                )
                run["comparison"] = compare(evaluation, reference)
            else:
                run["top10"] = [
                    {
                        "symbol": row.symbol,
                        "rank": row.rank,
                        "metric_values": row.values,
                    }
                    for row in evaluation.ranked[:10]
                ]
            runs.append(run)
        if publish:
            await db.commit()

    return {
        "mode": ("committed" if publish else "refused")
        if write
        else args.command
        if reference is not None
        else "dry_run",
        "session_date": day,
        "cutoff": cutoff,
        "computed_at": computed_at,
        "input_basis": inputs.basis,
        "runs": runs,
    }


def main(argv: list[str] | None = None) -> int:
    parser, args = _parse(argv)
    try:
        day, reference = args.date, None
        if args.command == "compare":
            if PRESETS[args.preset].family == "toss_v1":
                if args.toss is None or day is None:
                    raise ValueError("Toss presets require --toss and --date")
                reference = read_toss_full_set(args.toss, args.preset)
            else:
                if args.quantus is None:
                    raise ValueError("Quantus presets require --quantus")
                day, reference = read_quantus_top10(args.quantus, args.preset, day)
        cutoff = session_cutoff(day, datetime.now(UTC), args.cutoff)
        result = asyncio.run(
            _run_grades(day, cutoff, write=args.commit)
            if args.command == "grades"
            else _run(args, day, cutoff, reference)
        )
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 2 if result["mode"] == "refused" else 0


if __name__ == "__main__":
    raise SystemExit(main())
