"""SELECT-only fact loaders of the KR symbol funnel (hk 8013).

Every statement here is a plain ``SELECT``; ``assert_read_only`` checks the
whole set at import time and a test pins it. The caller owns the transaction
(``retro_v1.envelope.read_snapshot`` opens a ``REPEATABLE READ READ ONLY`` one).
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

QUERIES: dict[str, str] = {
    "universe": """
        SELECT symbol, nxt_eligible
        FROM public.kr_symbol_universe
        WHERE symbol IN :symbols
    """,
    "minutes": """
        SELECT symbol, venue, session_segment AS segment, count(*) AS n,
               min(time_utc) AS first_bar, min(retrieved_at) AS first_receipt
        FROM research.kr_candles_1m
        WHERE symbol IN :symbols AND time_utc >= :start_at AND time_utc < :end_at
          AND (batch_id IS NULL
               OR (batch_id NOT LIKE '%backfill%' AND batch_id NOT LIKE 'promote-%'))
        GROUP BY symbol, venue, session_segment
    """,
    "collector": """
        SELECT venue, session_segment AS segment, count(DISTINCT symbol) AS symbols
        FROM research.kr_candles_1m
        WHERE time_utc >= :start_at AND time_utc < :end_at
          AND (batch_id IS NULL
               OR (batch_id NOT LIKE '%backfill%' AND batch_id NOT LIKE 'promote-%'))
        GROUP BY venue, session_segment
    """,
    "pick_log": """
        SELECT DISTINCT symbol
        FROM review.screener_pick_log
        WHERE market = 'kr' AND admission = 'admitted' AND symbol IN :symbols
          AND recorded_at >= :start_at AND recorded_at < :end_at
    """,
    "first_capture": """
        SELECT DISTINCT symbol
        FROM public.invest_momentum_event_snapshots
        WHERE market = 'kr' AND trading_date = :day AND symbol IN :symbols
          AND order_type <> 'excluded'
    """,
    "holdings": """
        SELECT DISTINCT ON (broker) broker, observed_at, holdings::text AS body
        FROM review.candidate_scoring_holdings
        WHERE market = 'kr' AND observed_at < :end_at
        ORDER BY broker, observed_at DESC
    """,
    "runs": """
        SELECT id::text AS run_id, cutoff_at, stored_at,
               payload ->> 'policy_version' AS policy
        FROM review.candidate_scoring_runs
        WHERE market = 'kr' AND stored_at < :end_at AND cutoff_at >= :since
        ORDER BY cutoff_at, stored_at
    """,
    "run_rows": """
        SELECT r.id::text AS run_id, e ->> 'symbol' AS symbol, e::text AS body
        FROM review.candidate_scoring_runs r
        CROSS JOIN LATERAL jsonb_array_elements(
            CASE WHEN jsonb_typeof(r.payload -> 'buy') = 'array'
                 THEN r.payload -> 'buy' ELSE '[]'::jsonb END) AS e
        WHERE r.market = 'kr' AND r.stored_at < :end_at AND r.cutoff_at >= :since
          AND e ->> 'symbol' IN :symbols
    """,
    "plans": """
        SELECT p.id, p.symbol, p.market, p.state, p.reason_code,
               p.buy_limit_price, p.valid_until, b.cutoff_at, b.observed_at,
               p.mock_only, CAST(p.inputs ->> 'scoring_rank' AS integer) AS rank
        FROM public.level_plans p
        JOIN public.level_plan_batches b ON b.id = p.batch_id
        WHERE p.symbol IN :symbols AND p.market IN ('kr', 'kr_nxt')
          AND b.observed_at < :end_at AND b.observed_at >= :since
        ORDER BY b.observed_at, p.id
    """,
    "plan_batches": """
        SELECT market, observed_at
        FROM public.level_plan_batches
        WHERE market IN ('kr', 'kr_nxt')
          AND observed_at < :end_at AND observed_at >= :since
    """,
    "orders": """
        SELECT 'kis_mock_order_ledger' AS source, id::text AS ref, symbol, side,
               lifecycle_state AS state, NULL::numeric AS filled_qty,
               quantity, created_at AS at
        FROM review.kis_mock_order_ledger
        WHERE symbol IN :symbols AND created_at >= :start_at AND created_at < :end_at
        UNION ALL
        SELECT 'kiwoom_mock_order_ledger', id::text, symbol, side,
               lifecycle_state, filled_qty, quantity, created_at
        FROM review.kiwoom_mock_order_ledger
        WHERE market = 'kr' AND symbol IN :symbols
          AND created_at >= :start_at AND created_at < :end_at
        UNION ALL
        SELECT 'kis_live_order_ledger', id::text, symbol, side,
               lifecycle_state, filled_qty, quantity, created_at
        FROM review.kis_live_order_ledger
        WHERE symbol IN :symbols AND created_at >= :start_at AND created_at < :end_at
        UNION ALL
        SELECT 'toss_live_order_ledger', id::text, symbol, side,
               status, filled_qty, quantity, created_at
        FROM review.toss_live_order_ledger
        WHERE symbol IN :symbols AND created_at >= :start_at AND created_at < :end_at
        UNION ALL
        SELECT 'execution_intent_child', c.id::text, i.symbol, i.side,
               c.state, NULL::numeric, c.quantity_decimal, c.created_at
        FROM review.execution_child_requests c
        JOIN review.execution_intents i ON i.id = c.intent_id
        WHERE c.action = 'submit' AND i.symbol IN :symbols
          AND c.created_at >= :start_at AND c.created_at < :end_at
        UNION ALL
        SELECT 'execution_ledger', id::text, symbol, side,
               'filled', filled_qty, filled_qty, filled_at
        FROM review.execution_ledger
        WHERE quarantined_at IS NULL AND symbol IN :symbols
          AND filled_at >= :start_at AND filled_at < :end_at
    """,
}

_WRITE_WORDS = re.compile(
    r"\b(insert|update|delete|drop|alter|create|truncate|grant|revoke|copy|"
    r"merge|vacuum|call|do)\b",
    re.IGNORECASE,
)


def assert_read_only(queries: Mapping[str, str]) -> None:
    """Raise unless every statement is one plain SELECT (also pinned by a test)."""
    for name, sql in queries.items():
        head = sql.lstrip().split(None, 1)[0].lower()
        if head not in {"select", "with"}:
            raise ValueError(f"{name}: not a SELECT")
        if _WRITE_WORDS.search(sql):
            raise ValueError(f"{name}: contains a write keyword")


assert_read_only(QUERIES)

_EXPANDING = {
    "universe": ("symbols",),
    "minutes": ("symbols",),
    "pick_log": ("symbols",),
    "first_capture": ("symbols",),
    "run_rows": ("symbols",),
    "plans": ("symbols",),
    "orders": ("symbols",),
}


async def run(db: AsyncSession, name: str, **params: Any) -> list[dict[str, Any]]:
    statement = text(QUERIES[name])
    keys = _EXPANDING.get(name, ())
    if keys:
        statement = statement.bindparams(*(bindparam(k, expanding=True) for k in keys))
    result = await db.execute(statement, params)
    return [dict(row._mapping) for row in result]


def parse_run_row(body: str) -> dict[str, Any]:
    """One buy-board row of a stored run, reduced to what the funnel judges."""
    row = json.loads(body)
    factors = row.get("factors")
    not_used = (
        sorted(k for k, v in factors.items() if (v or {}).get("usage") != "used")
        if isinstance(factors, dict)
        else []
    )
    exclusion = row.get("exclusion_reason")
    return {
        "rank": row.get("rank"),
        "readiness": row.get("data_readiness"),
        "pending_news": row.get("pending_news"),
        "unavailable": row.get("score_unavailable_reason"),
        "exclusion": exclusion,
        "not_used": tuple(not_used),
    }


def holdings_contain(bodies: Sequence[str], symbol: str) -> bool:
    needle = f'"{symbol}"'
    return any(needle in body for body in bodies)


def decimal_or_none(value: Any) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def ts(value: Any) -> datetime | None:
    return value if isinstance(value, datetime) else None
