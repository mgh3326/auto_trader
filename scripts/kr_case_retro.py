"""Regenerate the per-case KR retro timeline tables from stored data (hk 7995).

Read-only. Every query is a SELECT run in a ``REPEATABLE READ READ ONLY``
transaction (the hk 7589 replay summary reads in its own second READ ONLY
transaction, so the two snapshots can differ by rows that arrive between them);
nothing is written, no broker or order module is imported and the
report goes to stdout (``--out`` writes a new file and never overwrites).

    DATABASE_URL=postgresql+asyncpg://reader@host/db \\
      uv run python -m scripts.kr_case_retro --date 2026-12-01 \\
        --symbols 105560,034020,000660 [--format md|json] [--out FILE]

For each symbol it prints, as markdown tables (or JSON):

1. when each stored input became knowable (first receipt time, not event time);
2. the candidate-scoring rows of every KR run of the day (rank, readiness,
   missing factors);
3. level-plan batches (stored plans for the symbol, and whether any KR batch
   exists at all);
4. minute-bar coverage per venue and session segment;
5. KRX daily bars and the hk 7589 session replay summary (``--book-tape-dir``
   decides whether the replay can judge fills; without it every fill is
   ``undeterminable``).

The operator's P2 pilot journal rows and per-broker holdings are read only with
``--include-private``; that output must stay out of the public repository.

Anything the stored data cannot answer is printed as ``unknown`` with the
missing source; nothing is guessed or filled with zero.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from collections.abc import Sequence
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from app.services.kr_session_replay.segments import KST, at_kst

DEFAULT_SYMBOLS = ("105560", "034020", "000660")
SYMBOL = re.compile(r"^[0-9A-Z]{6}$")
STATEMENT_TIMEOUT = "30s"

#: Full-window minute counts per (venue, stored segment). A shortfall means
#: "no row stored"; the data cannot tell a minute without trades from one that
#: was never collected, so the column is named a shortfall, not a gap.
EXPECTED_MINUTES = {
    ("NTX", "NXT_PRE"): 50,  # 08:00-08:49
    ("KRX", "KRX_REGULAR"): 390,  # 09:00-15:29
    ("NTX", "NXT_OVERLAP"): 380,  # 09:00-15:19
    ("NTX", "NXT_POST"): 260,  # 15:40-19:59
    ("KRX", "KRX_AFTER"): 240,  # 16:00-19:59
}

QUERIES: dict[str, str] = {
    "events": """
        SELECT source, category, left(coalesce(title, ''), 48) AS title,
               event_date, published_precision,
               coalesce(first_received_at, created_at) AS known_at,
               first_received_at IS NULL AS receipt_unproven,
               symbol
        FROM public.market_events
        WHERE market = 'kr' AND symbol IN :symbols
          AND event_date BETWEEN :from_day AND :to_day
        ORDER BY symbol, known_at, id
    """,
    "picks": """
        SELECT symbol, family, source, admission, admission_reason, rank,
               recorded_at AS known_at
        FROM review.screener_pick_log
        WHERE symbol IN :symbols AND recorded_at >= :start_at
          AND recorded_at < :end_at
        ORDER BY symbol, recorded_at
    """,
    "movers": """
        SELECT symbol, order_type, count(*) AS snapshots, min(rank) AS best_rank,
               min(snapshot_at) AS known_at
        FROM public.invest_momentum_event_snapshots
        WHERE symbol IN :symbols AND trading_date = :day AND market = 'kr'
        GROUP BY symbol, order_type
        ORDER BY symbol, known_at
    """,
    "batches": """
        SELECT symbol, venue, session_segment AS segment, count(*) AS rows,
               min(time) AS first_bar, max(time) AS last_bar,
               min(retrieved_at) AS first_receipt,
               max(retrieved_at) AS last_receipt,
               count(DISTINCT batch_id) AS batches,
               min(low) AS low, max(high) AS high
        FROM public.kr_candles_1m_evidence
        WHERE symbol IN :symbols AND time >= :start_at
          AND time < :end_at
          AND batch_id NOT ILIKE '%backfill%' AND batch_id NOT ILIKE 'promote-%'
        GROUP BY symbol, venue, session_segment
        ORDER BY symbol, venue, min(time)
    """,
    "first_batch": """
        SELECT DISTINCT ON (symbol, venue) symbol, venue,
               right(batch_id, 25) AS batch, retrieved_at AS known_at,
               time AS first_bar
        FROM public.kr_candles_1m_evidence
        WHERE symbol IN :symbols AND time >= :start_at
          AND time < :end_at
          AND batch_id NOT ILIKE '%backfill%' AND batch_id NOT ILIKE 'promote-%'
        ORDER BY symbol, venue, retrieved_at, time
    """,
    "runs": """
        SELECT r.cutoff_at, r.stored_at, r.venue, r.session,
               b.board, e ->> 'symbol' AS symbol, e ->> 'rank' AS rank,
               coalesce(e ->> 'buy_strength', e ->> 'reduce_basis') AS strength,
               e ->> 'data_readiness' AS readiness,
               e ->> 'score_unavailable_reason' AS unavailable,
               e ->> 'exclusion' AS exclusion,
               e ->> 'pending_news' AS pending_news,
               CASE WHEN jsonb_typeof(e -> 'factors') = 'object' THEN
                 (SELECT count(*) FROM jsonb_each(e -> 'factors') f(k, v)
                   WHERE v ->> 'usage' = 'used') END AS used,
               CASE WHEN jsonb_typeof(e -> 'factors') = 'object' THEN
                 (SELECT coalesce(string_agg(k, ',' ORDER BY k), '')
                    FROM jsonb_each(e -> 'factors') f(k, v)
                   WHERE v ->> 'usage' <> 'used') END AS not_used
        FROM review.candidate_scoring_runs r
        CROSS JOIN LATERAL (VALUES ('buy', r.payload -> 'buy'),
                                   ('sell', r.payload -> 'sell'),
                                   ('cash', r.payload -> 'cash_raising'))
                       AS b(board, arr)
        CROSS JOIN LATERAL jsonb_array_elements(
            CASE WHEN jsonb_typeof(b.arr) = 'array' THEN b.arr
                 ELSE '[]'::jsonb END) AS e
        WHERE r.market = 'kr' AND r.cutoff_at >= :start_at
          AND r.cutoff_at < :end_at AND e ->> 'symbol' IN :symbols
          AND (e ->> 'row_kind') IS DISTINCT FROM 'add_on'
        ORDER BY r.cutoff_at, e ->> 'symbol', b.board
    """,
    "collection_runs": """
        SELECT right(batch_id, 25) AS batch, min(retrieved_at) AS received_at,
               count(DISTINCT symbol) AS symbols
        FROM public.kr_candles_1m_evidence
        WHERE time >= :bar_from AND time < :end_at
          AND retrieved_at >= :start_at AND retrieved_at < :end_at
          AND batch_id LIKE 'session-minutes-kr-%'
        GROUP BY batch_id
        ORDER BY min(retrieved_at)
    """,
    "hint_coverage": """
        SELECT source, count(*) AS disclosures,
               count(*) FILTER (WHERE raw_payload_json ? 'impact_hint') AS with_hint
        FROM public.market_events
        WHERE market = 'kr' AND category = 'disclosure'
          AND event_date >= :from_day AND event_date <= :to_day
        GROUP BY source
        ORDER BY source
    """,
    "runs_total": """
        SELECT r.cutoff_at, r.venue, r.session,
               r.payload ->> 'policy_version' AS policy,
               r.payload ->> 'minimum_rank_readiness' AS min_readiness,
               jsonb_array_length(r.payload -> 'buy')
                   - jsonb_array_length(jsonb_path_query_array(
                       r.payload -> 'buy', '$[*] ? (@.row_kind == "add_on")'
                     )) AS buy_rows,
               jsonb_array_length(r.payload -> 'sell') AS sell_rows
        FROM review.candidate_scoring_runs r
        WHERE r.market = 'kr' AND r.cutoff_at >= :start_at
          AND r.cutoff_at < :end_at
        ORDER BY r.cutoff_at
    """,
    "plan_batches": """
        SELECT market, count(*) AS batches, min(observed_at) AS first_observed,
               max(observed_at) AS last_observed
        FROM public.level_plan_batches
        WHERE observed_at < :end_at
        GROUP BY market
        ORDER BY market
    """,
    "plans": """
        SELECT p.symbol, p.market, p.plan_version, p.state, p.reason_code,
               b.observed_at AS known_at, p.buy_limit_price, p.valid_until
        FROM public.level_plans p
        JOIN public.level_plan_batches b ON b.id = p.batch_id
        WHERE p.symbol IN :symbols AND p.market IN ('kr', 'kr_nxt')
          AND b.observed_at >= :start_at AND b.observed_at < :end_at
        ORDER BY p.symbol, b.observed_at
    """,
    "daily": """
        SELECT symbol, time AS bar_day, open, high, low, close, volume
        FROM public.kr_candles_1d
        WHERE symbol IN :symbols AND venue = 'KRX'
          AND time >= :from_day AND time < :after_day
        ORDER BY symbol, time
    """,
    "holdings": """
        SELECT broker, observed_at,
               jsonb_path_exists(holdings, '$[*] ? (@.symbol == $s)', jsonb_build_object('s', CAST(:symbol AS text))) AS holds
        FROM review.candidate_scoring_holdings
        WHERE market = 'kr' AND observed_at < :end_at
        ORDER BY observed_at
    """,
    "pilot": """
        SELECT signal_id, kind, at AS known_at,
               payload ->> 'side' AS side, payload ->> 'venue' AS venue,
               payload ->> 'price' AS price, payload ->> 'fill_price' AS fill_price,
               payload #>> '{book,bid}' AS bid, payload #>> '{book,ask}' AS ask,
               payload #>> '{book,bid_size}' AS bid_size,
               payload #>> '{book,ask_size}' AS ask_size,
               payload ->> 'reason' AS reason
        FROM review.kis_live_p2_nxt_events
        WHERE signal_id LIKE :pattern AND at >= :start_at AND at < :end_at
          AND (kind <> 'unresolved' OR payload->>'notice_delivered' IS DISTINCT FROM 'true')
        ORDER BY seq
    """,
}

_WRITE_WORDS = re.compile(
    r"\b(insert|update|delete|drop|alter|create|truncate|grant|revoke|copy|"
    r"merge|vacuum|call|do)\b",
    re.IGNORECASE,
)


def assert_read_only_sql(queries: dict[str, str]) -> None:
    """Raise unless every query is a plain SELECT (static guard, also tested)."""
    for name, sql in queries.items():
        head = sql.lstrip().split(None, 1)[0].lower()
        if head not in {"select", "with"}:
            raise ValueError(f"{name}: not a SELECT")
        if _WRITE_WORDS.search(sql):
            raise ValueError(f"{name}: contains a write keyword")


assert_read_only_sql(QUERIES)


def kst(value: Any) -> str:
    """KST clock text for a datetime; ``unknown`` for a missing value."""
    if value is None:
        return "unknown"
    if isinstance(value, datetime):
        return value.astimezone(KST).strftime("%m-%d %H:%M:%S")
    return str(value)


def _rows(result: Any) -> list[dict[str, Any]]:
    return [dict(row._mapping) for row in result]


async def _run(
    conn: AsyncConnection,
    name: str,
    params: dict[str, Any],
    *,
    expanding: Sequence[str] = (),
) -> list[dict[str, Any]]:
    statement = text(QUERIES[name])
    if expanding:
        statement = statement.bindparams(
            *(bindparam(key, expanding=True) for key in expanding)
        )
    return _rows(await conn.execute(statement, params))


async def read_only_transaction(conn: AsyncConnection) -> None:
    await conn.execute(
        text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
    )
    await conn.execute(text(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'"))


async def collect(
    conn: AsyncConnection,
    symbols: tuple[str, ...],
    day: date,
    *,
    include_private: bool = False,
) -> dict[str, Any]:
    """Run every query inside the caller's open (READ ONLY) transaction."""
    day_start = at_kst(day, time(0, 0))
    day_end = day_start + timedelta(days=1)
    prev_eve = day_start - timedelta(hours=9)  # 15:00 KST of the previous day
    window = {"start_at": day_start, "end_at": day_end}
    common = {"symbols": tuple(symbols), **window}
    data: dict[str, Any] = {
        "events": await _run(
            conn,
            "events",
            {
                "symbols": tuple(symbols),
                "from_day": day - timedelta(days=4),
                "to_day": day,
            },
            expanding=("symbols",),
        ),
        "picks": await _run(
            conn,
            "picks",
            {**common, "start_at": day_start - timedelta(days=1)},
            expanding=("symbols",),
        ),
        "movers": await _run(
            conn,
            "movers",
            {"symbols": tuple(symbols), "day": day},
            expanding=("symbols",),
        ),
        "batches": await _run(conn, "batches", common, expanding=("symbols",)),
        "first_batch": await _run(
            conn,
            "first_batch",
            common,
            expanding=("symbols",),
        ),
        "runs": await _run(
            conn,
            "runs",
            {**common, "start_at": prev_eve},
            expanding=("symbols",),
        ),
        "collection_runs": await _run(
            conn,
            "collection_runs",
            {
                "start_at": day_start + timedelta(hours=7, minutes=55),
                "end_at": day_start + timedelta(hours=9, minutes=40),
                "bar_from": day_start + timedelta(hours=7),
            },
        ),
        "hint_coverage": await _run(
            conn,
            "hint_coverage",
            {"from_day": date(day.year, day.month, 1), "to_day": day},
        ),
        "runs_total": await _run(conn, "runs_total", {**window, "start_at": prev_eve}),
        "plan_batches": await _run(conn, "plan_batches", {"end_at": day_end}),
        "plans": await _run(
            conn,
            "plans",
            {
                "symbols": tuple(symbols),
                "start_at": day_start - timedelta(days=3),
                "end_at": day_end,
            },
            expanding=("symbols",),
        ),
        "daily": await _run(
            conn,
            "daily",
            {
                "symbols": tuple(symbols),
                "from_day": datetime.combine(
                    day - timedelta(days=4), datetime.min.time(), KST
                ),
                "after_day": datetime.combine(
                    day + timedelta(days=1), datetime.min.time(), KST
                ),
            },
            expanding=("symbols",),
        ),
        "private_included": include_private,
        "holdings": {
            symbol: await _run(conn, "holdings", {"symbol": symbol, "end_at": day_end})
            if include_private
            else []
            for symbol in symbols
        },
        "pilot": {
            symbol: await _run(
                conn,
                "pilot",
                {
                    "pattern": f"%-{symbol}-%",
                    "start_at": day_start - timedelta(days=2),
                    "end_at": day_end,
                },
            )
            if include_private
            else []
            for symbol in symbols
        },
    }
    return data


# --------------------------------------------------------------------- render


def table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    """A markdown table; an empty body is printed as one ``none`` row."""
    out = [
        "| " + " | ".join(headers) + " |",
        "|" + "|".join("---" for _ in headers) + "|",
    ]
    body = rows or [["none"] + [""] * (len(headers) - 1)]
    for row in body:
        out.append(
            "| " + " | ".join(str(cell).replace("|", "/") for cell in row) + " |"
        )
    return "\n".join(out)


TIMELINE_HEADERS = ("known (KST)", "source", "what")
RUN_HEADERS = (
    "run cutoff (KST)",
    "board",
    "rank",
    "readiness",
    "used",
    "not used",
    "pending news",
    "why no rank",
)
COVERAGE_HEADERS = (
    "venue",
    "segment",
    "rows",
    "full window",
    "shortfall",
    "first bar",
    "last bar",
    "first receipt",
    "last receipt",
    "batches",
    "low",
    "high",
)
DAILY_HEADERS = ("day", "open", "high", "low", "close", "volume")


def timeline_rows(data: dict[str, Any], symbol: str) -> list[tuple[Any, ...]]:
    """Events ordered by when they became knowable (first receipt)."""
    entries: list[tuple[datetime, str, str]] = []
    for row in data["events"]:
        if row["symbol"] != symbol:
            continue
        proof = (
            ""
            if not row["receipt_unproven"]
            else " [receipt time unproven: created_at]"
        )
        entries.append(
            (
                row["known_at"],
                f"market_events/{row['source']}",
                f"{row['category']} event_date {row['event_date']} "
                f"precision={row['published_precision'] or 'none'}: {row['title']}{proof}",
            )
        )
    for row in data["picks"]:
        if row["symbol"] == symbol:
            entries.append(
                (
                    row["known_at"],
                    "screener_pick_log",
                    f"{row['family']}/{row['source']} {row['admission']}"
                    f" ({row['admission_reason']}) rank {row['rank']}",
                )
            )
    for row in data["movers"]:
        if row["symbol"] == symbol:
            entries.append(
                (
                    row["known_at"],
                    "intraday movers",
                    f"first capture {row['order_type']}, best rank {row['best_rank']},"
                    f" {row['snapshots']} snapshots",
                )
            )
    for row in data["first_batch"]:
        if row["symbol"] == symbol:
            entries.append(
                (
                    row["known_at"],
                    "session minutes",
                    f"first stored {row['venue']} bars received (earliest bar "
                    f"{kst(row['first_bar'])[6:]}, batch ...{row['batch']})",
                )
            )
    for row in data["runs"]:
        if row["symbol"] == symbol and _board_visible(data, row):
            entries.append(
                (
                    row["stored_at"],
                    "candidate_scoring_runs",
                    f"{row['board']} board rank {row['rank'] or 'none'}"
                    f" (cutoff {kst(row['cutoff_at'])[6:]})",
                )
            )
    for row in data["pilot"].get(symbol, []):
        book = (
            f" book bid {row['bid']} ask {row['ask']}"
            if row["bid"] or row["ask"]
            else ""
        )
        price = row["fill_price"] or row["price"]
        entries.append(
            (
                row["known_at"],
                "p2 pilot journal",
                f"{row['kind']} {row['side'] or ''} {row['venue'] or ''}"
                f"{' @' + price if price else ''}{book}".strip(),
            )
        )
    entries.sort(key=lambda item: (item[0], item[1]))
    return [(kst(when), source, what) for when, source, what in entries]


def _board_visible(data: dict[str, Any], row: dict[str, Any]) -> bool:
    """Sell and cash boards list only held positions: private, never public."""
    return row["board"] == "buy" or bool(data.get("private_included"))


def _ratio(value: str | None) -> str:
    try:
        return f"{float(value):.3f}" if value is not None else "unknown"
    except ValueError:
        return "unknown"


def run_rows(data: dict[str, Any], symbol: str) -> list[tuple[Any, ...]]:
    rows = []
    for row in data["runs"]:
        if row["symbol"] != symbol or not _board_visible(data, row):
            continue
        detail = row["used"] is not None and bool(row["used"] or row["not_used"])
        rows.append(
            (
                kst(row["cutoff_at"]),
                row["board"],
                row["rank"] or "none",
                _ratio(row["readiness"]),
                row["used"] if detail else "unknown (no factor detail stored)",
                (row["not_used"] or "-") if detail else "unknown",
                row["pending_news"] or "0",
                row["unavailable"] or row["exclusion"] or "-",
            )
        )
    return rows


def coverage_rows(data: dict[str, Any], symbol: str) -> list[tuple[Any, ...]]:
    rows = []
    for row in data["batches"]:
        if row["symbol"] != symbol:
            continue
        full = EXPECTED_MINUTES.get((row["venue"], row["segment"]))
        rows.append(
            (
                row["venue"],
                row["segment"],
                row["rows"],
                full if full is not None else "n/a",
                max(full - row["rows"], 0) if full is not None else "n/a",
                kst(row["first_bar"])[6:11],
                kst(row["last_bar"])[6:11],
                kst(row["first_receipt"])[6:],
                kst(row["last_receipt"])[6:],
                row["batches"],
                row["low"],
                row["high"],
            )
        )
    return rows


def daily_rows(data: dict[str, Any], symbol: str) -> list[tuple[Any, ...]]:
    return [
        (
            row["bar_day"].astimezone(KST).strftime("%m-%d"),
            row["open"],
            row["high"],
            row["low"],
            row["close"],
            row["volume"],
        )
        for row in data["daily"]
        if row["symbol"] == symbol
    ]


def plan_summary(data: dict[str, Any], symbol: str) -> list[str]:
    batches = {row["market"]: row for row in data["plan_batches"]}
    kr = [m for m in ("kr", "kr_nxt") if m in batches]
    lines = [
        "- KR level-plan batches stored (any date): "
        + (", ".join(f"{m}={batches[m]['batches']}" for m in kr) if kr else "none"),
        f"- stored plans for {symbol} on kr/kr_nxt: "
        f"{len([p for p in data['plans'] if p['symbol'] == symbol]) or 'none'}",
    ]
    if not kr:
        lines.append(
            "- why no KR batch exists: unknown (missing source: Dagu run history of"
            " `at-level-plans`, not stored in the database)"
        )
    return lines


def holdings_summary(data: dict[str, Any], symbol: str) -> str:
    snaps = data["holdings"].get(symbol, [])
    if not snaps:
        return "no KR holdings snapshot stored before the end of the day"
    first = snaps[0]["observed_at"]
    held = sorted({s["broker"] for s in snaps if s["holds"]})
    return f"KR holdings snapshots start {kst(first)}; brokers listing the symbol: " + (
        ", ".join(held) or "none"
    )


def replay_lines(replay: dict[str, Any] | None, symbol: str) -> list[str]:
    if replay is None:
        return ["- replay: unknown (not run)"]
    entry = next((s for s in replay["symbols"] if s["symbol"] == symbol), None)
    if entry is None:
        return ["- replay: unknown (symbol absent from the report)"]
    plan = entry["plan"]
    order = plan.get("would_be_order") or {}
    after = entry["session"]["nxt_after"]
    close = entry["session"]["krx_regular_close"]
    touch = (plan.get("entry") or {}).get("evidence") or {}
    return [
        f"- replay plan: {order.get('side', 'none')} limit {order.get('limit_price', 'n/a')}"
        f" (max {order.get('max_price', 'n/a')}, qty {order.get('quantity', 'n/a')},"
        f" target {order.get('target_price', 'n/a')}, stop {order.get('stop_price', 'n/a')})",
        f"- replay NXT after-hours range: low {after.get('low')} high {after.get('high')}"
        f" close {after.get('close')}; KRX regular close {close.get('close')}"
        f" ({close.get('basis')})",
        f"- replay entry: {(plan.get('entry') or {}).get('status')}"
        f" ({(plan.get('entry') or {}).get('reason')}); bar touch of the limit:"
        f" {touch.get('bar_start') or 'no bar reached it'}; outcome {plan.get('outcome')}"
        f" ({plan.get('outcome_reason')})",
    ]


def render_markdown(
    data: dict[str, Any],
    replay: dict[str, Any] | None,
    symbols: Sequence[str],
    day: date,
) -> str:
    out = [f"<!-- generated by scripts/kr_case_retro.py for {day.isoformat()} -->"]
    out.append("### KR scoring runs of the window (all symbols)")
    out.append(
        table(
            (
                "cutoff (KST)",
                "venue",
                "session",
                "policy",
                "min readiness",
                "buy rows",
                "sell rows",
            ),
            [
                (
                    kst(r["cutoff_at"]),
                    r["venue"],
                    r["session"],
                    r["policy"] or "unknown",
                    r["min_readiness"] or "none stored",
                    r["buy_rows"],
                    r["sell_rows"],
                )
                for r in data["runs_total"]
            ],
        )
    )
    out.append(
        "\n### Session-minutes runs 07:55-09:40 KST (distinct symbols stored per run)"
    )
    out.append(
        table(
            ("run (batch suffix)", "first receipt (KST)", "symbols stored"),
            [
                (r["batch"], kst(r["received_at"])[6:], r["symbols"])
                for r in data["collection_runs"]
            ],
        )
    )
    out.append("\n### KR disclosures carrying an impact_hint (month to date)")
    out.append(
        table(
            ("source", "disclosures", "with impact_hint"),
            [
                (r["source"], r["disclosures"], r["with_hint"])
                for r in data["hint_coverage"]
            ],
        )
    )
    for symbol in symbols:
        out.append(f"\n## {symbol}")
        out.append(f"\n<!-- generated:timeline {symbol} -->")
        out.append(table(TIMELINE_HEADERS, timeline_rows(data, symbol)))
        out.append(f"\n<!-- generated:runs {symbol} -->")
        out.append(table(RUN_HEADERS, run_rows(data, symbol)))
        out.append(f"\n<!-- generated:coverage {symbol} -->")
        out.append(table(COVERAGE_HEADERS, coverage_rows(data, symbol)))
        out.append(f"\n<!-- generated:daily {symbol} -->")
        out.append(table(DAILY_HEADERS, daily_rows(data, symbol)))
        out.append(f"\n<!-- generated:plan {symbol} -->")
        out.extend(plan_summary(data, symbol))
        if data.get("private_included"):
            out.append(f"- holdings: {holdings_summary(data, symbol)}")
        out.extend(replay_lines(replay, symbol))
    return "\n".join(out) + "\n"


def jsonable(value: Any) -> Any:
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [jsonable(v) for v in value]
    if hasattr(value, "as_tuple") or isinstance(value, UUID):  # Decimal, UUID
        return str(value)
    return value


# ------------------------------------------------------------------- command


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--date", type=date.fromisoformat, default=date(2026, 12, 1))
    parser.add_argument("--symbols", default=",".join(DEFAULT_SYMBOLS))
    parser.add_argument("--format", choices=("md", "json"), default="md")
    parser.add_argument("--out", type=Path, help="write to this new file")
    parser.add_argument("--book-tape-dir", type=Path)
    parser.add_argument("--decision-time", default="16:30")
    parser.add_argument("--no-replay", action="store_true")
    parser.add_argument(
        "--include-private",
        action="store_true",
        help="also read the operator's P2 pilot journal rows and per-broker holdings"
        " (never commit this output: the repository is public)",
    )
    parser.add_argument("--database-url-env", default="DATABASE_URL")
    args = parser.parse_args(argv)
    args.symbols = tuple(
        dict.fromkeys(p.strip().upper() for p in args.symbols.split(",") if p.strip())
    )
    bad = [s for s in args.symbols if not SYMBOL.fullmatch(s)]
    if bad or not args.symbols:
        parser.error(f"invalid KR symbols: {bad or 'none'}")
    return args


async def _collect_all(
    url: str, symbols: tuple[str, ...], day: date, include_private: bool = False
) -> dict[str, Any]:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn, conn.begin():
            await read_only_transaction(conn)
            return await collect(conn, symbols, day, include_private=include_private)
    finally:
        await engine.dispose()


def _replay(args: argparse.Namespace, url: str) -> dict[str, Any]:
    """The hk 7589 replay report, built from its own READ ONLY transaction."""
    from app.services.kr_session_replay.book_tape import read_book_tape
    from app.services.kr_session_replay.report import build_report
    from app.services.market_events.session_calendar import is_trading_session
    from scripts import kr_session_replay

    decision_at = at_kst(args.date, time.fromisoformat(args.decision_time))
    data = asyncio.run(
        kr_session_replay.collect(url, args.symbols, args.date, decision_at)
    )
    if args.book_tape_dir is not None:
        data["tapes"] = read_book_tape(args.book_tape_dir, args.date, args.symbols)
    return build_report(
        day=args.date,
        decision_at=decision_at,
        generated_at=datetime.now(KST),
        trading_day=is_trading_session("kr", args.date),
        symbols=args.symbols,
        **data,
    )


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.date < datetime.now(KST).date() - timedelta(days=90):
        print(
            "refused: date outside public minute retention (90 days)", file=sys.stderr
        )
        return 2
    if args.out is not None and args.out.exists():
        print(f"refused: {args.out} exists", file=sys.stderr)
        return 2
    url = os.environ.get(args.database_url_env)
    if not url:
        print(f"refused: {args.database_url_env} is not set", file=sys.stderr)
        return 2
    if not args.no_replay:
        decision_at = at_kst(args.date, time.fromisoformat(args.decision_time))
        if decision_at > datetime.now(KST):
            print("refused: decision time is in the future", file=sys.stderr)
            return 2
    data = asyncio.run(_collect_all(url, args.symbols, args.date, args.include_private))
    replay = None
    if not args.no_replay:
        replay = _replay(args, url)
    if args.format == "json":
        rendered = json.dumps(
            jsonable({"data": data, "replay": replay}), ensure_ascii=False, indent=2
        )
    else:
        rendered = render_markdown(data, replay, args.symbols, args.date)
    if args.out is None:
        print(rendered)
    else:
        with args.out.open("x", encoding="utf-8") as handle:
            handle.write(rendered + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
