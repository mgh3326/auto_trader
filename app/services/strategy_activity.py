"""Read-only, source-aware projections for a strategy's activity."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.level_plan_mock_executor.constants import ARMS
from app.services.level_plans.trigger_rules import RULE_VERSION as PLAN_V2_RULE_VERSION
from app.services.level_plans.vocabulary import (
    MARKETS,
    PLAN_STRATEGY_PREFIX,
    live_batch_predicate,
)
from app.services.level_plans.vocabulary import (
    RULES_VERSION as PLAN_V1_RULE_VERSION,
)

_MARKET_PLAN_MARKETS = {
    "kr": ("kr", "kr_nxt"),
    "us": ("us",),
    "us_day": ("us_day",),
    "upbit": ("upbit",),
}


#: Active plan rows returned per plan market (one more is read to detect a cut).
PLANNED_ORDERS_PER_MARKET = 20

#: Every rule version a level plan row is stored with.
_PLAN_RULE_VERSIONS: tuple[str, ...] = (PLAN_V1_RULE_VERSION, PLAN_V2_RULE_VERSION)


def plan_scope(strategy_id: str) -> tuple[list[str], list[str]]:
    """The plan rule versions and E1 strategy ids a registry strategy covers.

    Registry ids do not all equal the id plans and intents carry:
    ``level_plan.<rule_version>`` is the id plan rows and the E1 issuer use; the
    registry fixture ``level-plan-v1`` (runbook strategy-registry.md) names the
    level plan rules as a whole; the paired mock arms
    ``level_plan.v1.<arm>`` (hk 8225) trade the same plans under their own id.
    """
    if strategy_id == PLAN_V1_RULE_VERSION:
        return list(_PLAN_RULE_VERSIONS), [
            f"{PLAN_STRATEGY_PREFIX}{version}" for version in _PLAN_RULE_VERSIONS
        ]
    if not strategy_id.startswith(PLAN_STRATEGY_PREFIX):
        return [], [strategy_id]
    rest = strategy_id.removeprefix(PLAN_STRATEGY_PREFIX)
    if rest.startswith("v1.") and rest.removeprefix("v1.") in ARMS:
        return list(_PLAN_RULE_VERSIONS), [strategy_id]
    return [rest], [strategy_id]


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

    # What the strategy would order next: the active rows of its rule version in
    # the same newest live batch that Fillwire stratrun reads from
    # /trading/api/level-plans/v2. Read-only; nothing here triggers or issues.
    rule_version = strategy_id.removeprefix(PLAN_STRATEGY_PREFIX)
    rule_versions, e1_strategies = plan_scope(strategy_id)
    planned_orders: list[dict[str, Any]] = []
    if plan_markets and rule_versions:
        planned_orders, sources["planned_orders"] = await _source(
            db,
            "planned_orders",
            f"""
            SELECT * FROM (
                SELECT p.id AS plan_id, p.market, p.symbol, p.plan_version, p.side,
                       p.session, p.venue, p.account_type, p.horizon,
                       p.quote_currency, p.price_lower, p.price_upper,
                       p.buy_limit_price, p.quantity, p.notional,
                       p.sell_target_price, p.stop_price, p.invalidation_price,
                       p.valid_until, p.mock_only, p.trigger_kind, p.trigger_params,
                       p.price_method, p.rule_version, p.created_at,
                       ROW_NUMBER() OVER (
                           PARTITION BY p.market
                           ORDER BY p.symbol, p.plan_version DESC, p.id DESC
                       ) AS market_rank
                  FROM public.level_plan_batches b
                  JOIN public.level_plans p
                    ON p.batch_id = b.id AND p.market = b.market
                 WHERE b.market = ANY(CAST(:markets AS text[]))
                   AND {live_batch_predicate("b")} AND p.state = 'active'
                   AND p.rule_version = ANY(CAST(:rule_versions AS text[]))
                   AND b.id = (SELECT latest.id FROM public.level_plan_batches latest
                                WHERE latest.market = b.market
                                  AND {live_batch_predicate("latest")}
                                ORDER BY latest.observed_at DESC, latest.id DESC
                                LIMIT 1)
            ) ranked
             WHERE market_rank <= :per_market_probe
             ORDER BY market, market_rank
            """,
            {
                "markets": plan_markets,
                "rule_versions": rule_versions,
                "per_market_probe": PLANNED_ORDERS_PER_MARKET + 1,
            },
        )
        # One extra row per market proves truncation; a market cut at the
        # bound is named so the board never reads the cut as "no more plans".
        truncated = sorted(
            {
                row["market"]
                for row in planned_orders
                if row["market_rank"] > PLANNED_ORDERS_PER_MARKET
            }
        )
        planned_orders = [
            {key: value for key, value in row.items() if key != "market_rank"}
            for row in planned_orders
            if row["market_rank"] <= PLANNED_ORDERS_PER_MARKET
        ]
        if sources["planned_orders"].get("available"):
            sources["planned_orders"]["truncated_markets"] = truncated
    else:
        sources["planned_orders"] = {"available": True}

    # E1 intents issued for this strategy and the child requests sent under them
    # (write-ahead journal state, refusal reason, broker order id). An intent
    # without a child is issued but not yet sent.
    execution_children, sources["execution_children"] = await _source(
        db,
        "execution_children",
        """
        SELECT i.id AS intent_id, i.account, i.venue, i.symbol, i.side,
               i.level_plan_id, i.plan_version, i.level_plan_leg,
               i.limit_price_krw AS intent_limit_price,
               CAST(COALESCE(i.max_quantity_decimal, i.max_quantity) AS text)
                   AS max_quantity,
               i.expires_at, i.created_at AS issued_at,
               c.idempotency_key, c.action,
               CAST(COALESCE(c.quantity_decimal, c.quantity) AS text) AS quantity,
               c.limit_price_krw,
               c.state, c.refusal_reason, c.broker_order_id,
               c.created_at AS requested_at, c.finished_at,
               COALESCE(c.created_at, i.created_at) AS created_at
          FROM review.execution_intents i
          LEFT JOIN review.execution_child_requests c ON c.intent_id = i.id
         WHERE i.strategy = ANY(CAST(:strategies AS text[]))
         ORDER BY COALESCE(c.created_at, i.created_at) DESC, c.id DESC NULLS LAST
         LIMIT 20
        """,
        {"strategies": e1_strategies},
    )
    for row in execution_children:
        # Toss US intents keep USD cents in the *_krw columns (hk 8354).
        row["price_unit"] = "usd_cents" if row.get("account") == "toss_live" else "krw"

    # stratrun level_plan writes its shadow decisions to stdout only. Report the
    # gap instead of an empty, successful-looking list.
    sources["stratrun_shadow_decisions"] = {
        "available": False,
        "reason": "not_persisted",
    }

    # Live P2/P6 journals carry the exact selected plan id in immutable event
    # payloads. Resolve the plan's rule version in SQL before projecting events.
    live_events: list[dict[str, Any]] = []
    for name, table in (
        ("kis_live_p2_nxt_events", "review.kis_live_p2_nxt_events"),
        ("kis_us_daymarket_pilot_events", "review.kis_us_daymarket_pilot_events"),
    ):
        exclude_receipts = (
            "AND (e.kind <> 'unresolved' OR e.payload->>'notice_delivered' IS DISTINCT FROM 'true')"
            if name == "kis_live_p2_nxt_events"
            else ""
        )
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
             {exclude_receipts}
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
            """
            SELECT MIN(latest.next_review_date) AS next_review_date
              FROM (
                    SELECT DISTINCT ON (t.account_ref, t.market, t.symbol)
                           t.account_ref, t.market, t.symbol, t.next_review_date
                      FROM review.long_horizon_theses t
                     WHERE t.market = ANY(CAST(:markets AS text[]))
                     ORDER BY t.account_ref, t.market, t.symbol,
                              t.created_at DESC, t.id DESC
              ) latest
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
        "planned_orders": planned_orders,
        "execution_children": execution_children,
        "stratrun_shadow_decisions": [],
        "next_review_date": next_review_date,
        "sources": sources,
    }


def _activity_time(row: dict[str, Any]) -> str:
    return str(row.get("created_at") or row.get("at") or row.get("activity_at") or "")
