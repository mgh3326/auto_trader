"""Why was a KR symbol not bought? One closed reason per stage, from stored data (hk 8013).

Read-only. Every query is a SELECT in one ``REPEATABLE READ READ ONLY``
transaction; nothing is written, no broker or order module is imported, and the
rows are exactly the ones the ``get_kr_symbol_funnel`` MCP tool returns.

    DATABASE_URL=postgresql+asyncpg://reader@host/db \\
      uv run python -m scripts.kr_symbol_funnel --date 2026-12-02 \\
        --symbols 005930,000660 [--sessions nxt_pre,regular] \\
        [--format md|json] [--out FILE] [--book-tape-dir DIR]

Stages (in order): nxt_eligibility, collection_target, first_minute,
candidate_scoring, level_plan, trigger_order, then a ``verdict`` row. Each stage
is ``passed``, ``blocked`` with one reason (not_targeted | delayed |
condition_not_met | policy_hold | order_unfilled), ``unknown`` (the missing
source is named) or ``not_reached``. ``--book-tape-dir`` (the fillwire NXT book
tape) only adds the first recorded quote of NXT sessions to ``first_minute``.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from datetime import date, datetime
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.timezone import today_kst
from app.services.kr_symbol_funnel import render, service


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--date", type=date.fromisoformat, default=None)
    parser.add_argument("--symbols", required=True)
    parser.add_argument("--sessions", default="")
    parser.add_argument("--format", choices=("md", "json"), default="md")
    parser.add_argument("--out", type=Path, help="write to this new file")
    parser.add_argument("--book-tape-dir", type=Path)
    parser.add_argument("--database-url-env", default="DATABASE_URL")
    args = parser.parse_args(argv)
    try:
        args.symbols = service.normalize_symbols(args.symbols.split(","))
        names = [s.strip() for s in args.sessions.split(",") if s.strip()]
        service.select_sessions(names)
    except service.FunnelInputError as exc:
        parser.error(str(exc))
    args.sessions = names
    return args


def first_quotes(
    tape_dir: Path, day: date, symbols: tuple[str, ...], sessions: list[str]
) -> dict[tuple[str, str], tuple[datetime | None, str]]:
    """First recorded NXT quote per (symbol, NXT session); other sessions: n/a."""
    from app.services.kr_session_replay.book_tape import read_book_tape

    tapes = read_book_tape(tape_dir, day, symbols)
    out: dict[tuple[str, str], tuple[datetime | None, str]] = {}
    for spec in service.select_sessions(sessions):
        for symbol in symbols:
            if not spec.is_nxt:
                out[(symbol, spec.name)] = (None, "not_applicable:tape_is_nxt_only")
                continue
            tape = tapes.get(symbol)
            if tape is None or tape.status != "available":
                reason = getattr(tape, "reason", None) or "no_tape"
                out[(symbol, spec.name)] = (None, f"book_tape:{reason}")
                continue
            start = service.at_kst(day, spec.start)
            end = service.at_kst(day, spec.end)
            seen = [q.received_at for q in tape.quotes if start <= q.received_at < end]
            out[(symbol, spec.name)] = (
                (min(seen), "book_tape") if seen else (None, "book_tape:no_quote")
            )
    return out


async def run(args: argparse.Namespace, url: str) -> list[dict]:
    if url.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + url.removeprefix("postgresql://")
    engine = create_async_engine(url)
    try:
        async with AsyncSession(engine) as db:
            day = args.date or today_kst()
            quotes = (
                first_quotes(args.book_tape_dir, day, args.symbols, args.sessions)
                if args.book_tape_dir
                else None
            )
            return await service.trace(
                db,
                args.symbols,
                day,
                sessions=args.sessions or None,
                fixed_list=fixed_list(),
                first_quotes=quotes,
            )
    finally:
        await engine.dispose()


def fixed_list() -> tuple[str, ...]:
    from app.core.config import settings

    return tuple(
        s.strip().upper()
        for s in settings.SESSION_MINUTES_FIXED_SYMBOLS_KR.split(",")
        if s.strip()
    )


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.out is not None and args.out.exists():
        print(f"refused: {args.out} exists", file=sys.stderr)
        return 2
    url = os.environ.get(args.database_url_env)
    if not url:
        print(f"refused: {args.database_url_env} is not set", file=sys.stderr)
        return 2
    rows = asyncio.run(run(args, url))
    rendered = render.as_json(rows) if args.format == "json" else render.markdown(rows)
    if args.out is None:
        print(rendered)
    else:
        with args.out.open("x", encoding="utf-8") as handle:
            handle.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
