"""Read-only CLI for the Upbit virtual fill and the first-capture retro (hk 7591).

Two subcommands, both read-only:

* ``fill`` — judge decisions from a JSON file against the displayed top of book at
  each decision time. Books come from the fillwire recorder files
  (``--recorder-root``, proves size) and/or the stored candidate snapshots
  (``public.upbit_exec_candidate_rows``, no size).
* ``retro`` — first-capture retro for surging symbols on one KST day.

Every database read runs in one READ ONLY transaction with an 8 s statement
timeout. The database URL is read from the environment variable named by
``--database-url-env``; it is never printed. Errors print the exception class only.
Nothing here places, previews, cancels or changes an order.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from research.upbit_virtual_fill import contracts as c
from research.upbit_virtual_fill import retro
from research.upbit_virtual_fill.books import recorder_books_at, top_from_snapshot_row
from research.upbit_virtual_fill.decisions import DecisionFileError, load_decisions
from research.upbit_virtual_fill.model import TopBook, is_usable, simulate, summarize
from research.upbit_virtual_fill.reader import (
    load_bars,
    load_first_candidate_rows,
    load_known_instruments,
    load_notices,
    load_snapshot_top_at,
)

_SYMBOL = re.compile(r"^[A-Z0-9]{1,20}$")


class CliError(ValueError):
    """Bad arguments or missing configuration. Printed as-is, with no values."""


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m research.upbit_virtual_fill",
        description="Upbit virtual fills and first-capture retro (read-only, hk 7591).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    fill = sub.add_parser("fill", help="judge decisions against the top of book")
    fill.add_argument("--decisions", required=True, help="decision JSON file")
    fill.add_argument(
        "--recorder-root",
        default=None,
        help="fillwire recorder root (…/recordings) holding upbit/YYYY-MM-DD/*.jsonl",
    )
    fill.add_argument(
        "--book-source",
        choices=("auto", "recorder", "snapshot"),
        default="auto",
        help="auto: recorder frame, else stored snapshot (default)",
    )
    fill.add_argument(
        "--database-url-env",
        default="DATABASE_URL",
        help="environment variable holding the database URL (default DATABASE_URL)",
    )
    fill.add_argument("--out", default=None, help="write the JSON report here")

    retro = sub.add_parser("retro", help="first-capture retro for one KST day")
    retro.add_argument("--date", required=True, help="KST day, YYYY-MM-DD")
    retro.add_argument(
        "--symbols",
        default=",".join(c.RETRO_SYMBOLS),
        help="comma-separated base symbols (default: the 2026-11-30 surge set)",
    )
    retro.add_argument(
        "--database-url-env",
        default="DATABASE_URL",
        help="environment variable holding the database URL (default DATABASE_URL)",
    )
    retro.add_argument("--format", choices=("markdown", "json"), default="markdown")
    retro.add_argument("--out", default=None, help="write the report here")

    args = parser.parse_args(argv)
    if (
        args.command == "fill"
        and args.book_source == "recorder"
        and not args.recorder_root
    ):
        parser.error("--book-source recorder needs --recorder-root")
    return args


def _engine(env_name: str):
    from sqlalchemy.ext.asyncio import create_async_engine

    url = os.environ.get(env_name)
    if not url:
        raise CliError(f"environment variable {env_name} is not set")
    return create_async_engine(url)


async def _read_only(engine):
    """A session whose only transaction is READ ONLY with a statement timeout."""
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncSession

    session = AsyncSession(bind=engine)
    await session.execute(text("SET TRANSACTION READ ONLY"))
    await session.execute(text("SET LOCAL statement_timeout = '8s'"))
    return session


async def _fill(args: argparse.Namespace) -> dict[str, Any]:
    decisions = load_decisions(Path(args.decisions))
    markets = sorted({d.market for d in decisions})
    books: dict[str, TopBook | None] = {}
    missing: dict[str, list[str]] = {}
    use_recorder = args.recorder_root is not None and args.book_source != "snapshot"
    use_snapshot = args.book_source in ("auto", "snapshot")
    if use_recorder:
        root = Path(args.recorder_root)
        for market in markets:
            instants = {
                d.decision_id: d.decided_at for d in decisions if d.market == market
            }
            found, gaps = recorder_books_at(root, market, instants)
            books.update(found)
            missing[market] = gaps
    # A recorder book suppresses the snapshot only when the simulator would
    # accept it; a stale recorder frame must not mask a usable snapshot.
    pending = [
        d
        for d in decisions
        if args.book_source == "snapshot" or not is_usable(d, books.get(d.decision_id))
    ]
    snapshot_consulted = use_snapshot and bool(pending)
    if snapshot_consulted:
        engine = _engine(args.database_url_env)
        try:
            session = await _read_only(engine)
            try:
                for decision in pending:
                    row = await load_snapshot_top_at(
                        session,
                        decision.market,
                        decision.decided_at,
                        decision.decided_at - timedelta(days=1),
                    )
                    top = None if row is None else top_from_snapshot_row(row)
                    held = books.get(decision.decision_id)
                    if is_usable(decision, top) or held is None:
                        books[decision.decision_id] = top
                    # else: keep the stale recorder frame so the audit shows it
            finally:
                await session.rollback()
                await session.close()
        finally:
            await engine.dispose()
    results = [simulate(d, books.get(d.decision_id)) for d in decisions]
    return {
        "mode": "fill",
        "rules_version": c.RULES_VERSION,
        "fee_rate_per_side": format(c.FEE_RATE_PER_SIDE, "f"),
        "book_age_limit_seconds": int(c.BOOK_MAX_AGE.total_seconds()),
        "book_sources_consulted": (
            (["recorder_frame"] if use_recorder else [])
            + (["stored_snapshot"] if snapshot_consulted else [])
        ),
        "recorder_missing_days": missing,
        "summary": summarize(results),
        "results": [r.as_dict() for r in results],
        "not_modeled": [
            "deeper book levels: fills stop at the displayed top size",
            "resting orders that later cross: not modeled",
            "minimum order size and tick size: not checked",
            "unsupported session and permission refused: no order path exists here",
        ],
    }


def _symbols(raw: str) -> list[str]:
    symbols = [s.strip().upper() for s in raw.split(",") if s.strip()]
    if not symbols:
        raise CliError("--symbols must name at least one symbol")
    for symbol in symbols:
        if not _SYMBOL.fullmatch(symbol):
            raise CliError("--symbols entries must be base symbols like EUL")
    return sorted(set(symbols))


async def _retro(args: argparse.Namespace) -> dict[str, Any]:
    try:
        day = date.fromisoformat(args.date)
    except ValueError as exc:
        raise CliError("--date must be YYYY-MM-DD") from exc
    symbols = _symbols(args.symbols)
    markets = [f"KRW-{s}" for s in symbols]
    day_start = datetime.combine(day, time(0), tzinfo=c.KST)
    day_end = day_start + timedelta(days=1)
    engine = _engine(args.database_url_env)
    try:
        session = await _read_only(engine)
        try:
            bars = await load_bars(session, markets, day_start, day_end)
            known = await load_known_instruments(session, markets)
            first_rows, counts = await load_first_candidate_rows(
                session, markets, day_start, day_end
            )
            notices = await load_notices(session, symbols)
        finally:
            await session.rollback()
            await session.close()
    finally:
        await engine.dispose()
    return retro.build_report(
        day_start=day_start,
        day_end=day_end,
        symbols=symbols,
        bars=bars,
        known_instruments=known,
        first_candidates=first_rows,
        candidate_counts=counts,
        notices=notices,
    )


_REPO_ROOT = Path(__file__).resolve().parents[2]


def _check_out(out: str | None) -> None:
    """Reports can carry account holdings: keep them out of the public checkout."""
    if out is None:
        return
    target = Path(out).expanduser().resolve()
    if target == _REPO_ROOT or _REPO_ROOT in target.parents:
        raise CliError("--out must be outside the repository checkout")


def _emit(text: str, out: str | None) -> None:
    if out is None:
        sys.stdout.write(text)
        return
    Path(out).write_text(text, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        _check_out(args.out)
        if args.command == "fill":
            report = asyncio.run(_fill(args))
            _emit(json.dumps(report, ensure_ascii=False, indent=2) + "\n", args.out)
        else:
            report = asyncio.run(_retro(args))
            if args.format == "json":
                _emit(json.dumps(report, ensure_ascii=False, indent=2) + "\n", args.out)
            else:
                _emit(retro.render_markdown(report), args.out)
    except (CliError, DecisionFileError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # the class only: messages may carry a URL or a value
        print(f"error: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
