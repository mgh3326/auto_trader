"""Replay one KR session day per symbol from stored data (hk 7589).

Read-only. Dry by default: the JSON report goes to stdout and nothing is
written. ``--out PATH`` writes the same report to a new file (an existing
file is never overwritten, so earlier reports are never rewritten). No order
of any kind is created.

    uv run python -m scripts.kr_session_replay --date 2026-12-01 \\
        --symbols 000660,005930,000270 [--decision-time 16:30] \\
        [--book-tape-dir /var/lib/fillwire-serve/kis-tape/kis-book] [--out FILE]

``--book-tape-dir`` is the fillwire KIS book tape root (``<UTC date>/kr.jsonl``
or ``kr.jsonl.gz``); its NXT books (H0NXASP0) decide the fills (hk 7639).
Without it every fill is ``undeterminable``.

The database URL is read from the environment variable named by
``--database-url-env`` (default ``DATABASE_URL``); it should name a reader.
Every query runs in one ``REPEATABLE READ READ ONLY`` transaction.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from datetime import date, datetime, time
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.services.kr_session_replay import reader
from app.services.kr_session_replay.book_tape import read_book_tape
from app.services.kr_session_replay.report import build_report
from app.services.kr_session_replay.segments import KST, at_kst
from app.services.market_events.session_calendar import is_trading_session

DEFAULT_SYMBOLS = ("000660", "005930", "000270")
SYMBOL = re.compile(r"^[0-9A-Z]{6}$")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--date", type=date.fromisoformat, help="KST session date")
    parser.add_argument("--symbols", default=",".join(DEFAULT_SYMBOLS))
    parser.add_argument(
        "--decision-time",
        type=time.fromisoformat,
        default=time(16, 30),
        help="KST clock of the decision (default 16:30)",
    )
    parser.add_argument("--out", type=Path, help="write the report to this new file")
    parser.add_argument(
        "--book-tape-dir",
        type=Path,
        help="fillwire KIS book tape root holding <UTC date>/kr.jsonl[.gz]",
    )
    parser.add_argument("--database-url-env", default="DATABASE_URL")
    args = parser.parse_args(argv)
    args.symbols = tuple(
        dict.fromkeys(
            part.strip().upper() for part in args.symbols.split(",") if part.strip()
        )
    )
    bad = [symbol for symbol in args.symbols if not SYMBOL.fullmatch(symbol)]
    if bad or not args.symbols:
        parser.error(f"invalid KR symbols: {bad or 'none'}")
    return args


async def collect(
    url: str, symbols: tuple[str, ...], day: date, decision_at: datetime
) -> dict:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn, conn.begin():
            await conn.execute(
                text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            )
            await conn.execute(text("SET LOCAL statement_timeout = '30s'"))
            return {
                "minutes": await reader.minute_bars(conn, symbols, day),
                "daily": await reader.daily_bars(conn, symbols, day, decision_at),
                "official": await reader.official_closes(conn, symbols, day),
                "eligibility": await reader.nxt_eligibility(conn, symbols),
                "tapes": await reader.nxt_quote_tape(conn, symbols, day),
            }
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    now = datetime.now(KST)
    day = args.date or now.date()
    decision_at = at_kst(day, args.decision_time)
    if decision_at > now:
        print("refused: decision time is in the future", file=sys.stderr)
        return 2
    if args.out is not None and args.out.exists():
        print(f"refused: {args.out} exists", file=sys.stderr)
        return 2
    if args.book_tape_dir is not None and not args.book_tape_dir.is_dir():
        print(f"refused: {args.book_tape_dir} is not a directory", file=sys.stderr)
        return 2
    url = os.environ.get(args.database_url_env)
    if not url:
        print(f"refused: {args.database_url_env} is not set", file=sys.stderr)
        return 2
    data = asyncio.run(collect(url, args.symbols, day, decision_at))
    if args.book_tape_dir is not None:
        data["tapes"] = read_book_tape(args.book_tape_dir, day, args.symbols)
    report = build_report(
        day=day,
        decision_at=decision_at,
        generated_at=datetime.now(KST),
        trading_day=is_trading_session("kr", day),
        symbols=args.symbols,
        **data,
    )
    rendered = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=False)
    if args.out is None:
        print(rendered)
    else:
        with args.out.open("x", encoding="utf-8") as handle:
            handle.write(rendered + "\n")
        print(f"wrote {args.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
