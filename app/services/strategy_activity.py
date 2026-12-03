"""Read-only, source-aware projections for a strategy's activity."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.level_plans.vocabulary import MARKETS, live_batch_predicate

_MARKET_PLAN_MARKETS = {
    "kr": ("kr", "kr_nxt"),
    "us": ("us",),
    "us_day": ("us_day",),
    "upbit": ("upbit",),
}


def _plain(row: Any) -> dict[str, Any]:
    return dict(row._mapping if hasattr(row, "_mapping") else row)


async def _read(
    db: AsyncSession, sql: str, params: dict[str, Any]
) -> list[dict[str, Any]]:
    # A savepoint lets a missing optional source be reported without poisoning
    # the request transaction and hiding data from the remaining readers.
    async with db.begin_nested():
        result = await db.execute(text(sql), params)
        return [_plain(row) for row in result.mappings().all()]


async def _source(
    db: AsyncSession,
    name: str,
    sql: str,
    params: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    try:
        return await _read(db, sql, params), {"available": True}
    except Exception as exc:  # optional source failures must be visible, not empty
        return [], {"available": False, "reason": type(exc).__name__}


async def strategy_activity(
    db: AsyncSession,
    *,
    strategy_id: str,
    stage: str,
    markets: Sequence[str],
    history: list[dict[str, Any]],
) -> dict[str, Any]:
    plan_markets = sorted(
        {
            plan_market
            for market in markets
            for plan_market in _MARKET_PLAN_MARKETS.get(
                market, (market,) if market in MARKETS else ()
            )
        }
    )
    params = {"strategy_id": strategy_id}
    sources: dict[str, dict[str, Any]] = {}

    orders, sources["mock_strategy_orders"] = await _source(
        db,
        "mock_strategy_orders",
        """
        SELECT id, strategy_id, venue, symbol, side, status, opened_at, closed_at,
               COALESCE(
                   closed_at,
                   opened_at,
                   NULLIF(meta->>'recorded_at', '')::timestamptz
               ) AS activity_at,
               entry_price, exit_price, realized_pnl, meta
          FROM review.mock_strategy_orders
         WHERE strategy_id = :strategy_id
         ORDER BY COALESCE(
                      closed_at,
                      opened_at,
                      NULLIF(meta->>'recorded_at', '')::timestamptz
                  ) DESC NULLS LAST,
                  id DESC
         LIMIT 100
        """,
        params,
    )

    kis_signals, sources["kis_mock_signal_ledger"] = await _source(
        db,
        "kis_mock_signal_ledger",
        """
        SELECT id, strategy, signal_source, symbol, side, decision, outcome_state,
               suppressed_reason, intended_quantity, intended_price, created_at
          FROM review.kis_mock_signal_ledger
         WHERE strategy = :strategy_id
         ORDER BY created_at DESC, id DESC
         LIMIT 100
        """,
        params,
    )
    kiwoom_signals, sources["kiwoom_mock_signal_ledger"] = await _source(
        db,
        "kiwoom_mock_signal_ledger",
        """
        SELECT id, strategy, signal_source, symbol, side, decision, outcome_state,
               suppressed_reason, intended_quantity, intended_price, created_at
          FROM review.kiwoom_mock_signal_ledger
         WHERE strategy = :strategy_id
         ORDER BY created_at DESC, id DESC
         LIMIT 100
        """,
        params,
    )

    kis_fills, sources["kis_mock_order_ledger"] = await _source(
        db,
        "kis_mock_order_ledger",
        """
        SELECT id, strategy, symbol, side, lifecycle_state, status, quantity, price,
               amount, fee, trade_date, created_at, correlation_id
          FROM review.kis_mock_order_ledger
         WHERE strategy = :strategy_id AND lifecycle_state IN ('fill', 'reconciled')
         ORDER BY created_at DESC, id DESC
         LIMIT 100
        """,
        params,
    )
    kiwoom_fills, sources["kiwoom_mock_order_ledger"] = await _source(
        db,
        "kiwoom_mock_order_ledger",
        """
        SELECT id, strategy, symbol, side, status, lifecycle_state, filled_qty,
               avg_fill_price, fee, trade_date, created_at, correlation_id
          FROM review.kiwoom_mock_order_ledger
         WHERE strategy = :strategy_id AND COALESCE(filled_qty, 0) > 0
         ORDER BY created_at DESC, id DESC
         LIMIT 100
        """,
        params,
    )

    watch_reasons: list[dict[str, Any]] = []
    if plan_markets:
        watch_reasons, sources["level_plan_watch_reasons"] = await _source(
            db,
            "level_plan_watch_reasons",
            f"""
            SELECT DISTINCT ON (p.market, p.symbol) p.id AS plan_id, p.market, p.symbol,
                   p.reason_code, p.reason_detail, p.rationale_codes, p.created_at
              FROM public.level_plan_batches b
              JOIN public.level_plans p ON p.batch_id = b.id AND p.market = b.market
             WHERE b.market = ANY(CAST(:markets AS text[]))
               AND {live_batch_predicate("b")} AND p.state = 'watch'
               AND b.id = (SELECT latest.id FROM public.level_plan_batches latest
                            WHERE latest.market = b.market
                              AND {live_batch_predicate("latest")}
                            ORDER BY latest.observed_at DESC, latest.id DESC LIMIT 1)
             ORDER BY p.market, p.symbol, p.created_at DESC, p.id DESC
             LIMIT 20
            """,
            {"markets": plan_markets},
        )
    else:
        sources["level_plan_watch_reasons"] = {"available": True}

    # The executor prints preflight refusals but does not persist them. Do not
    # turn missing durable evidence into an empty, successful-looking result.
    sources["level_plan_executor_refusals"] = {
        "available": False,
        "reason": "not_persisted",
    }
    executor_refusals: list[dict[str, Any]] = []

    # Live P2/P6 journals carry the exact selected plan id in immutable event
    # payloads. Resolve the plan's rule version in SQL before projecting events.
    rule_version = strategy_id.removeprefix("level_plan.")
    live_events: list[dict[str, Any]] = []
    for name, table in (
        ("kis_live_p2_nxt_events", "review.kis_live_p2_nxt_events"),
        ("kis_us_daymarket_pilot_events", "review.kis_us_daymarket_pilot_events"),
    ):
        rows, sources[name] = await _source(
            db,
            name,
            f"""
            WITH plan_entries AS (
                SELECT c.signal_id
                  FROM {table} c
                  JOIN public.level_plans p
                    ON c.payload->>'level_plan_id' ~ '^[0-9]+$'
                   AND p.id = CASE
                       WHEN c.payload->>'level_plan_id' ~ '^[0-9]+$'
                       THEN (c.payload->>'level_plan_id')::bigint
                       ELSE NULL
                   END
                 WHERE c.kind = 'claim' AND c.payload->>'side' = 'buy'
                   AND p.market = ANY(CAST(:markets AS text[]))
                   AND p.rule_version = :rule_version
            ), tracked_signals AS (
                SELECT signal_id FROM plan_entries
                UNION
                SELECT exit_claim.signal_id
                  FROM {table} exit_claim
                  JOIN plan_entries entry
                    ON exit_claim.payload->>'entry_signal_id' = entry.signal_id
                 WHERE exit_claim.kind = 'claim'
                   AND exit_claim.payload->>'side' = 'sell'
            )
            SELECT e.signal_id, e.kind, e.at, e.payload
              FROM {table} e
             WHERE e.signal_id IN (SELECT signal_id FROM tracked_signals)
             ORDER BY e.at DESC, e.signal_id DESC
             LIMIT 100
            """,
            {"rule_version": rule_version, "markets": plan_markets},
        )
        live_events.extend({"source": name, **row} for row in rows)

    thesis_dates: list[dict[str, Any]] = []
    if plan_markets:
        thesis_dates, sources["long_horizon_theses"] = await _source(
            db,
            "long_horizon_theses",
            f"""
            SELECT MIN(latest.next_review_date) AS next_review_date
              FROM (
                    SELECT DISTINCT ON (p.market, p.symbol)
                           p.market, p.symbol, p.horizon, p.next_review_date
                      FROM public.level_plan_batches b
                      JOIN public.level_plans p
                        ON p.batch_id = b.id AND p.market = b.market
                     WHERE b.market = ANY(CAST(:markets AS text[]))
                       AND {live_batch_predicate("b")}
                     ORDER BY p.market, p.symbol, b.observed_at DESC, b.id DESC, p.id DESC
              ) latest
             WHERE latest.horizon = 'long' AND latest.next_review_date IS NOT NULL
            """,
            {"markets": plan_markets},
        )
    else:
        sources["long_horizon_theses"] = {"available": True}

    signals = [{"source": "kis_mock_signal_ledger", **row} for row in kis_signals] + [
        {"source": "kiwoom_mock_signal_ledger", **row} for row in kiwoom_signals
    ]
    signals.extend({"source": "mock_strategy_orders", **row} for row in orders)
    signals.extend(
        {"source": row["source"], **row}
        for row in live_events
        if row.get("kind") in {"claim", "signal", "ack", "unresolved", "rejected"}
    )
    fills = [
        {"source": "mock_strategy_orders", **row}
        for row in orders
        if row.get("status") in {"partially_filled", "filled", "closed"}
        or row.get("exit_price") is not None
    ]
    fills.extend({"source": "kis_mock_order_ledger", **row} for row in kis_fills)
    fills.extend({"source": "kiwoom_mock_order_ledger", **row} for row in kiwoom_fills)
    fills.extend(
        {"source": row["source"], **row}
        for row in live_events
        if row.get("kind") == "filled"
    )
    next_review_date = min(
        (
            str(row["next_review_date"])
            for row in thesis_dates
            if row.get("next_review_date") is not None
        ),
        default=None,
    )
    status = {
        "backtest_passed": "research",
        "live_candidate": "research",
        "mock_running": "mock_running",
        "live": "live_running",
        "paused": "research",
        "retired": "research",
    }.get(stage, "research")
    return {
        "strategy_id": strategy_id,
        "stage": stage,
        "history": history,
        "status": status,
        "signals": sorted(signals, key=_activity_time, reverse=True)[:20],
        "fills": sorted(fills, key=_activity_time, reverse=True)[:20],
        "why_not_bought": {
            "level_plan_watch_reasons": watch_reasons,
            "executor_refusals": executor_refusals,
        },
        "next_review_date": next_review_date,
        "sources": sources,
    }


def _activity_time(row: dict[str, Any]) -> str:
    return str(row.get("created_at") or row.get("at") or row.get("activity_at") or "")
