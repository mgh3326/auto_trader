"""Read-only operator entry point for hk 8359."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import asyncpg  # noqa: E402

from research.crypto_drop_case.case import (  # noqa: E402
    END,
    MARKETS,
    START,
    build_case,
    write_case,
)

QUERIES = {
    "review.candidate_scoring_runs": """
        SELECT id, cutoff_at, stored_at, payload FROM review.candidate_scoring_runs
        WHERE market = 'upbit' AND (cutoff_at BETWEEN $1 AND $2 OR stored_at BETWEEN $1 AND $2)
        ORDER BY cutoff_at, stored_at, id
    """,
    "public.level_plan_batches / public.level_plans": """
        SELECT p.id, p.batch_id, b.observed_at, b.cutoff_at, b.created_at AS batch_created_at,
               p.created_at, p.state, p.reason_code, p.reason_detail, p.rationale_codes,
               p.buy_limit_price, p.buy_max_price, p.sell_target_price, p.stop_price,
               p.invalidation_price, p.valid_until, p.quantity
        FROM public.level_plan_batches b JOIN public.level_plans p ON p.batch_id = b.id
        WHERE b.market = 'upbit' AND p.market = 'upbit' AND p.symbol = 'KRW-BTC'
          AND b.observed_at BETWEEN $1 AND $2 ORDER BY b.observed_at, p.id
    """,
    "public.upbit_exec_candidate_snapshots / public.upbit_exec_candidate_rows": """
        SELECT s.id, s.observed_at, s.anchor_at, s.created_at, r.executable, r.reasons,
               r.spread_bp, r.book_received_at, r.market_event_state,
               r.payload->'book' AS book, r.deposit_withdrawal
        FROM public.upbit_exec_candidate_snapshots s
        JOIN public.upbit_exec_candidate_rows r ON r.snapshot_id = s.id
        WHERE r.market = 'KRW-BTC' AND s.observed_at BETWEEN $1 AND $2
        ORDER BY s.observed_at, s.id
    """,
    "review.candidate_scoring_holdings": """
        SELECT id, observed_at, created_at, holdings, reasons
        FROM review.candidate_scoring_holdings
        WHERE market = 'crypto' AND broker = 'upbit' AND observed_at BETWEEN $1 AND $2
        ORDER BY observed_at, id
    """,
    "public.market_events": """
        SELECT id, symbol, title, source_event_id, provider_created_at, provider_updated_at,
               first_received_at, raw_payload_json->>'notice_kind' AS notice_kind
        FROM public.market_events WHERE source = 'upbit_notice'
          AND (symbol IN ('BTC', 'KRW-BTC') OR symbol IS NULL OR 'BTC' = ANY(symbols))
          AND first_received_at BETWEEN $1 AND $2 ORDER BY first_received_at, id
    """,
    "review.live_order_ledger": """
        SELECT id, created_at, trade_date, order_time, reconciled_at, order_no,
               side, quantity, price, amount, status, lifecycle_state, reason, exit_reason,
               correlation_id, filled_qty, avg_fill_price
        FROM review.live_order_ledger WHERE broker = 'upbit' AND market = 'crypto'
          AND (market_symbol = 'KRW-BTC' OR (market_symbol IS NULL AND symbol IN ('BTC', 'KRW-BTC')))
          AND (created_at BETWEEN $1 AND $2 OR trade_date BETWEEN $1 AND $2
               OR reconciled_at BETWEEN $1 AND $2) ORDER BY created_at, id
    """,
    "review.order_proposals / review.order_proposal_rungs": """
        SELECT p.id, p.proposal_id, p.created_at, p.updated_at, p.approved_at, p.validated_at,
               p.side, p.lifecycle_state, p.void_reason, p.exit_reason, p.thesis,
               p.correlation_id, p.decision_id, r.broker_order_id, r.rung_index,
               r.quantity, r.limit_price, r.state AS rung_state,
               r.void_reason AS rung_void_reason, r.correlation_id AS rung_correlation_id,
               r.updated_at AS rung_updated_at
        FROM review.order_proposals p LEFT JOIN review.order_proposal_rungs r ON r.proposal_pk = p.id
        WHERE p.market = 'crypto' AND p.account_mode = 'upbit' AND p.symbol IN ('BTC', 'KRW-BTC')
          AND (p.created_at BETWEEN $1 AND $2 OR p.updated_at BETWEEN $1 AND $2
               OR p.approved_at BETWEEN $1 AND $2) ORDER BY p.created_at, p.id, r.rung_index
    """,
    "public.upbit_execution_pilot_events": """
        SELECT e.id, e.occurred_at, e.event - 'account_ref' AS event,
               e.event->>'market' IS NULL AND NOT COALESCE(link.btc, false)
                   AS market_unattributed
        FROM public.upbit_execution_pilot_events e
        LEFT JOIN LATERAL (
            SELECT bool_or(related.event->>'market' = 'KRW-BTC') AS btc
            FROM public.upbit_execution_pilot_events related
            WHERE related.event->>'market' IS NOT NULL AND (
                 related.event->>'key' = e.event->>'key'
                 OR related.event->>'signal_id' = e.event->>'signal_id'
            )
        ) link ON e.event->>'market' IS NULL
        WHERE e.occurred_at BETWEEN $1 AND $2 AND (
            e.event->>'market' = 'KRW-BTC' OR link.btc OR (
                e.event->>'market' IS NULL AND link.btc IS NULL
                AND e.event->>'kind' = 'decision'
            )
        ) ORDER BY e.occurred_at, e.id
    """,
}
CANDLES = """
    SELECT i.venue_symbol AS market, c.time, c.open, c.high, c.low, c.close,
           c.source, c.source_event_at, c.ingested_at
    FROM public.crypto_candles_1m c
    JOIN public.crypto_instruments i ON i.id = c.instrument_id
    WHERE i.venue = 'upbit' AND i.product = 'spot' AND i.venue_symbol = ANY($3::text[])
      AND c.time >= $1 AND c.time < $2 AND c.is_closed ORDER BY c.time
"""


async def select_rows(
    connection: asyncpg.Connection, sql: str, *args: object
) -> list[dict] | None:
    # A source not deployed yet is a gap. The savepoint preserves the shared snapshot.
    try:
        async with connection.transaction():
            return [dict(row) for row in await connection.fetch(sql, START, END, *args)]
    except (asyncpg.UndefinedTableError, asyncpg.InsufficientPrivilegeError):
        return None


async def read_case(dsn: str, recording_root: Path) -> dict:
    connection = await asyncpg.connect(
        dsn.replace("postgresql+asyncpg://", "postgresql://", 1),
        timeout=15,
        command_timeout=60,
    )
    try:
        await connection.set_type_codec(
            "jsonb", schema="pg_catalog", encoder=json.dumps, decoder=json.loads
        )
        async with connection.transaction(isolation="repeatable_read", readonly=True):
            sources = {}
            for source, sql in QUERIES.items():
                sources[source] = await select_rows(connection, sql)
            bars = await select_rows(connection, CANDLES, MARKETS)
    finally:
        await connection.close()
    return build_case(sources, bars or [], recording_root)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-url-env", required=True)
    parser.add_argument("--recording-root", type=Path, required=True)
    parser.add_argument(
        "--output", type=Path, required=True, help="확장자가 없는 출력 경로"
    )
    args = parser.parse_args()
    dsn = os.environ.get(args.database_url_env)
    if not dsn:
        parser.error(f"환경 변수 미설정: {args.database_url_env}")
    try:
        report = asyncio.run(read_case(dsn, args.recording_root))
        write_case(report, args.output)
    except (asyncpg.PostgresError, OSError, ValueError, TimeoutError) as exc:
        parser.exit(1, f"사례 생성 실패 ({type(exc).__name__})\n")


if __name__ == "__main__":
    main()
