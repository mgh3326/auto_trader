"""Append-only writer for level-plan batches (hk 7464).

``insert_batch`` is the only write surface. The plan version is assigned under
a per-symbol advisory lock so two producers writing the same symbol never pick
the same version; the tables themselves refuse UPDATE, DELETE and TRUNCATE.
"""

from __future__ import annotations

import json
from datetime import date
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.level_plans import v2, versioning
from app.services.level_plans.producer import MarketPlans, input_sha256

__all__ = ["insert_batch", "lock_binance_publication"]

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
_LOCK_BINANCE_PUBLICATION = text(
    "SELECT pg_advisory_xact_lock(hashtextextended('level-plan-batch:binance', 7464))"
)
_LOCK_BINANCE_PUBLICATION_SHARED = text(
    "SELECT pg_advisory_xact_lock_shared("
    "hashtextextended('level-plan-batch:binance', 7464))"
)


async def lock_binance_publication(db: AsyncSession, *, shared: bool) -> None:
    """Order publisher commits against sends, including dropped symbols."""
    await db.execute(
        _LOCK_BINANCE_PUBLICATION_SHARED if shared else _LOCK_BINANCE_PUBLICATION
    )


_NEXT_VERSION = text(
    """
    SELECT COALESCE(max(plan_version), 0) + 1
      FROM public.level_plans
     WHERE market = :market AND symbol = :symbol
    """
)

#: The newest stored plan of a symbol: its version and execution fields.
_LATEST = text(
    f"""
    SELECT plan_version, {", ".join(versioning.EXECUTION_FIELDS)}
      FROM public.level_plans
     WHERE market = :market AND symbol = :symbol
     ORDER BY plan_version DESC, id DESC
     LIMIT 1
    """
)

_INSERT_PLAN = text(
    """
    INSERT INTO public.level_plans
      (batch_id, market, symbol, plan_version, state, reason_code,
       rationale_codes, quote_currency, buy_limit_price, buy_max_price,
       quantity, notional, sell_target_price, stop_price, invalidation_price,
       valid_until, budget, budget_source, data_cutoff, last_bar_at, mock_only,
       atr, support_price, resistance_price, reason_detail, input_sha256, inputs,
       scoring_run_id, session, venue, account_type, side, rule_version, horizon,
       trigger_kind, trigger_params, price_method, price_lower, price_upper,
       price_params, judgement, thesis_state, next_review_date)
    VALUES
      (:batch_id, :market, :symbol, :plan_version, :state, :reason_code,
       :rationale_codes, :quote_currency, :buy_limit_price, :buy_max_price,
       :quantity, :notional, :sell_target_price, :stop_price,
       :invalidation_price, :valid_until, :budget, :budget_source,
       :data_cutoff, :last_bar_at, :mock_only, :atr, :support_price,
       :resistance_price, :reason_detail, :input_sha256, CAST(:inputs AS jsonb),
       CAST(:scoring_run_id AS uuid), :session, :venue, :account_type, :side,
       :rule_version, :horizon, :trigger_kind,
       CAST(:trigger_params AS jsonb), :price_method, :price_lower, :price_upper,
       CAST(:price_params AS jsonb), :judgement, :thesis_state, :next_review_date)
    """
)


async def insert_batch(db: AsyncSession, batch: MarketPlans) -> int:
    """Insert one market batch and its plans; the caller owns the transaction."""
    if batch.publication_block_reason is not None:
        raise ValueError(batch.publication_block_reason)
    scoring_run_id = _scoring_run_id(batch.params)
    if batch.market == "binance":
        await lock_binance_publication(db, shared=False)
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
        inputs = batch.inputs.get(plan.symbol, {})
        # A held symbol's reduce, hold or watch row arrives with its v2 fields fixed
        # (hk 8024); every other plan gets the buy rule.
        fields = plan.v2 or v2.derive_buy(
            market=plan.market,
            state=plan.state,
            buy_limit_price=plan.buy_limit_price,
            buy_max_price=plan.buy_max_price,
            quantity=plan.quantity,
            mock_only=plan.mock_only,
            cutoff_at=batch.cutoff_at,
        )
        plan_version = await _plan_version(db, plan.market, plan.symbol, plan, fields)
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
                "scoring_run_id": scoring_run_id,
                "session": fields.session,
                "venue": fields.venue,
                "account_type": fields.account_type,
                "side": fields.side,
                "rule_version": fields.rule_version,
                "horizon": fields.horizon,
                "trigger_kind": fields.trigger_kind,
                "trigger_params": (
                    None
                    if fields.trigger_params is None
                    else _json(fields.trigger_params)
                ),
                "price_method": fields.price_method,
                "price_lower": fields.price_lower,
                "price_upper": fields.price_upper,
                "price_params": (
                    None if fields.price_params is None else _json(fields.price_params)
                ),
                "judgement": fields.judgement,
                "thesis_state": fields.thesis_state,
                "next_review_date": review_date(fields.next_review_date),
            },
        )
    return batch_id


def review_date(value: str | None) -> date | None:
    """The candidate carries ISO text; the stored column is a date."""

    return None if value is None else date.fromisoformat(value)


async def _plan_version(
    db: AsyncSession, market: str, symbol: str, plan, fields
) -> int:
    """Keep the newest version when the plan's execution is unchanged, else advance.

    Runs under the per-symbol advisory lock, so two producers cannot disagree.
    """
    latest = (
        (await db.execute(_LATEST, {"market": market, "symbol": symbol}))
        .mappings()
        .first()
    )
    if latest is None:
        return 1
    candidate = {
        "state": plan.state,
        "side": fields.side,
        "horizon": fields.horizon,
        "rule_version": fields.rule_version,
        "venue": fields.venue,
        "session": fields.session,
        "account_type": fields.account_type,
        "trigger_kind": fields.trigger_kind,
        "trigger_params": fields.trigger_params,
        "price_method": fields.price_method,
        "price_lower": fields.price_lower,
        "price_upper": fields.price_upper,
        "price_params": fields.price_params,
        "quantity": plan.quantity,
        "valid_until": plan.valid_until,
        "invalidation_price": plan.invalidation_price,
        "stop_price": plan.stop_price,
        "sell_target_price": plan.sell_target_price,
        "judgement": fields.judgement,
        "thesis_state": fields.thesis_state,
        "next_review_date": fields.next_review_date,
    }
    # next_review_date is ISO text on the candidate and a date on the stored row.
    if versioning.execution_key(candidate) == versioning.execution_key(latest):
        return int(latest["plan_version"])
    return int(
        (
            await db.execute(_NEXT_VERSION, {"market": market, "symbol": symbol})
        ).scalar_one()
    )


def _scoring_run_id(params: dict) -> str | None:
    """The scoring run that fed this batch, normalised to a canonical UUID."""
    run_id = params.get("scoring_run_id")
    return None if run_id is None else str(UUID(str(run_id)))


def _json(payload: dict) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
