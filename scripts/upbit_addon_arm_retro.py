"""Read-only retrospective of three Upbit add-on arms (hk 8495).

``--conditions`` is a frozen hypothesis table (see
``docs/research/8495-upbit-addon-conditions-2026-12-05.json``). The report goes
to stdout, or to a new ``--out`` file. Only stored minute bars and in-effect
ledger fills are read, in one read-only transaction; nothing is ordered.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--from", dest="start", required=True, type=datetime.fromisoformat
    )
    parser.add_argument("--to", dest="end", required=True, type=datetime.fromisoformat)
    parser.add_argument("--conditions", required=True, type=Path)
    parser.add_argument("--out", type=Path, help="new file; never overwritten")
    return parser.parse_args(argv)


async def _read(conditions: Any, window: Any) -> dict[str, Any]:
    from app.core.db import AsyncSessionLocal
    from app.services.upbit_addon_arm_retro.report import read_report

    async with AsyncSessionLocal() as db:
        return await read_report(db, conditions, window)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.out is not None and args.out.exists():
        print(f"refused: {args.out} exists", file=sys.stderr)
        return 2
    from app.services.retro_v1.envelope import RetroReadError
    from app.services.upbit_addon_arm_retro.report import Conditions

    try:
        conditions = Conditions.model_validate_json(
            args.conditions.read_text(encoding="utf-8")
        )
        window = conditions.window(args.start, args.end, datetime.now(UTC))
    except (OSError, ValidationError, ValueError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    try:
        report = asyncio.run(_read(conditions, window))
    except (RetroReadError, OSError) as exc:
        print(f"read failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out is None:
        print(rendered)
    else:
        with args.out.open("x", encoding="utf-8") as handle:
            handle.write(rendered + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
