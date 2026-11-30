"""Append-only writer for level-plan batches (hk 7464).

``insert_batch`` is the only write surface. The plan version is assigned under
a per-symbol advisory lock so two producers writing the same symbol never pick
the same version; the tables themselves refuse UPDATE, DELETE and TRUNCATE.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.level_plans.producer import MarketPlans, input_sha256

__all__ = ["insert_batch"]

_INSERT_BATCH = text(
    """
    INSERT INTO public.level_plan_batches
      (market, observed_at, cutoff_at, session_date, rules_version, params,
       watchlist_state, warnings, plan_count)
    VALUES
      (:market, :observed_at, :cutoff_at, :session_date, :rules_version,
       CAST(:params AS jsonb), :watchlist_state, :warnings, :plan_count)
    RETURNING id
    """
)

_LOCK_SYMBOL = text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 7464))")

_NEXT_VERSION = text(
    """
    SELECT COALESCE(max(plan_version), 0) + 1
      FROM public.level_plans
     WHERE market = :market AND symbol = :symbol
    """
)

_INSERT_PLAN = text(
    """
    INSERT INTO public.level_plans
      (batch_id, market, symbol, plan_version, state, reason_code,
       rationale_codes, quote_currency, buy_limit_price, buy_max_price,
       quantity, notional, sell_target_price, stop_price, invalidation_price,
       valid_until, budget, budget_source, data_cutoff, last_bar_at, mock_only,
       atr, support_price, resistance_price, reason_detail, input_sha256, inputs)
    VALUES
      (:batch_id, :market, :symbol, :plan_version, :state, :reason_code,
       :rationale_codes, :quote_currency, :buy_limit_price, :buy_max_price,
       :quantity, :notional, :sell_target_price, :stop_price,
       :invalidation_price, :valid_until, :budget, :budget_source,
       :data_cutoff, :last_bar_at, :mock_only, :atr, :support_price,
       :resistance_price, :reason_detail, :input_sha256, CAST(:inputs AS jsonb))
    """
)


async def insert_batch(db: AsyncSession, batch: MarketPlans) -> int:
    """Insert one market batch and its plans; the caller owns the transaction."""
    batch_id = (
        await db.execute(
            _INSERT_BATCH,
            {
                "market": batch.market,
                "observed_at": batch.observed_at,
                "cutoff_at": batch.cutoff_at,
                "session_date": batch.session_date,
                "rules_version": batch.rules_version,
                "params": _json(batch.params),
                "watchlist_state": batch.watchlist_state,
                "warnings": list(batch.warnings),
                "plan_count": len(batch.plans),
            },
        )
    ).scalar_one()

    for plan in batch.plans:
        key = f"level-plan:{plan.market}:{plan.symbol}"
        await db.execute(_LOCK_SYMBOL, {"key": key})
        plan_version = (
            await db.execute(
                _NEXT_VERSION, {"market": plan.market, "symbol": plan.symbol}
            )
        ).scalar_one()
        inputs = batch.inputs.get(plan.symbol, {})
        await db.execute(
            _INSERT_PLAN,
            {
                "batch_id": batch_id,
                "market": plan.market,
                "symbol": plan.symbol,
                "plan_version": plan_version,
                "state": plan.state,
                "reason_code": plan.reason_code,
                "rationale_codes": list(plan.rationale_codes),
                "quote_currency": plan.quote_currency,
                "buy_limit_price": plan.buy_limit_price,
                "buy_max_price": plan.buy_max_price,
                "quantity": plan.quantity,
                "notional": plan.notional,
                "sell_target_price": plan.sell_target_price,
                "stop_price": plan.stop_price,
                "invalidation_price": plan.invalidation_price,
                "valid_until": plan.valid_until,
                "budget": plan.budget,
                "budget_source": plan.budget_source,
                "data_cutoff": plan.data_cutoff,
                "last_bar_at": plan.last_bar_at,
                "mock_only": plan.mock_only,
                "atr": plan.atr,
                "support_price": plan.support_price,
                "resistance_price": plan.resistance_price,
                "reason_detail": plan.reason_detail,
                "input_sha256": input_sha256(inputs),
                "inputs": _json(inputs),
            },
        )
    return batch_id


def _json(payload: dict) -> str:
    import json

    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
