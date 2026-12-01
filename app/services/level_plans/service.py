"""Read side of level plans: the current batch per market (hk 7464)."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["read_as_of", "read_current", "read_derived_for_run"]

_BATCH = text(
    """
    SELECT id, market, observed_at, cutoff_at, session_date, rules_version,
           params, watchlist_state, warnings, plan_count
      FROM public.level_plan_batches
     WHERE market = :market
     ORDER BY observed_at DESC, id DESC
     LIMIT 1
    """
)

_PLAN_COLUMNS = """symbol, plan_version, state, reason_code, rationale_codes,
           quote_currency, buy_limit_price, buy_max_price, quantity, notional,
           sell_target_price, stop_price, invalidation_price, valid_until,
           budget, budget_source, data_cutoff, last_bar_at, mock_only, atr,
           support_price, resistance_price, reason_detail, input_sha256"""

_ROWS = text(
    f"""
    SELECT {_PLAN_COLUMNS}
      FROM public.level_plans
     WHERE batch_id = :batch_id
       AND (CAST(:state AS text) IS NULL OR state = CAST(:state AS text))
       AND (CAST(:symbol AS text) IS NULL OR symbol = CAST(:symbol AS text))
     ORDER BY symbol
    """
)


def _dec(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def _at(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


async def read_current(
    db: AsyncSession,
    market: str,
    *,
    state: str | None = None,
    symbol: str | None = None,
) -> dict[str, Any] | None:
    """Return the newest batch for ``market`` with its rows, or ``None``."""
    batch = (await db.execute(_BATCH, {"market": market})).first()
    if batch is None:
        return None
    rows = (
        await db.execute(
            _ROWS,
            {"batch_id": batch.id, "state": state, "symbol": symbol},
        )
    ).all()
    return {
        "market": batch.market,
        "generated_at": _at(batch.observed_at),
        "cutoff_at": _at(batch.cutoff_at),
        "session_date": batch.session_date.isoformat(),
        "rules_version": batch.rules_version,
        "params": batch.params,
        "watchlist_state": batch.watchlist_state,
        "warnings": list(batch.warnings or ()),
        "plan_count": batch.plan_count,
        "plans": [_plan(row) for row in rows],
    }


def _plan(row) -> dict[str, Any]:
    return {
        "symbol": row.symbol,
        "plan_version": row.plan_version,
        "state": row.state,
        "reason_code": row.reason_code,
        "rationale_codes": list(row.rationale_codes or ()),
        "quote_currency": row.quote_currency,
        "buy_limit_price": _dec(row.buy_limit_price),
        "buy_max_price": _dec(row.buy_max_price),
        "quantity": _dec(row.quantity),
        "notional": _dec(row.notional),
        "sell_target_price": _dec(row.sell_target_price),
        "stop_price": _dec(row.stop_price),
        "invalidation_price": _dec(row.invalidation_price),
        "valid_until": _at(row.valid_until),
        "budget": _dec(row.budget),
        "budget_source": row.budget_source,
        "data_cutoff": _at(row.data_cutoff),
        "last_bar_at": _at(row.last_bar_at),
        "mock_only": row.mock_only,
        "atr": _dec(row.atr),
        "support_price": _dec(row.support_price),
        "resistance_price": _dec(row.resistance_price),
        "reason_detail": row.reason_detail,
        "input_sha256": row.input_sha256,
    }


#: Newest plan per symbol built from one candidate-scoring run (hk 7906). The
#: run id lives in the plan inputs, so this is a derivation of the run, not
#: point-in-time evidence for it.
_DERIVED = text(
    f"""
    SELECT DISTINCT ON (level_plans.symbol)
           {_PLAN_COLUMNS}, level_plans.market, b.rules_version, b.observed_at
      FROM public.level_plans
      JOIN public.level_plan_batches b
        ON b.id = level_plans.batch_id AND b.market = level_plans.market
     WHERE level_plans.market = :market
       AND level_plans.inputs->>'scoring_run_id' = :run_id
       AND level_plans.symbol IN :symbols
     ORDER BY level_plans.symbol, b.observed_at DESC, level_plans.plan_version DESC
    """
).bindparams(bindparam("symbols", expanding=True))


async def read_derived_for_run(
    db: AsyncSession, market: str, run_id: str, symbols: list[str]
) -> dict[str, dict[str, Any]]:
    """Plans built from ``run_id``, newest per symbol, keyed by symbol."""
    if not symbols:
        return {}
    rows = (
        await db.execute(
            _DERIVED, {"market": market, "run_id": run_id, "symbols": symbols}
        )
    ).all()
    return {
        row.symbol: {
            **_plan(row),
            "market": market,
            "rules_version": row.rules_version,
            "observed_at": row.observed_at,
            "scoring_run_id": run_id,
            "derived_after_cutoff": True,
        }
        for row in rows
    }


_AS_OF = text(
    f"""
    SELECT {_PLAN_COLUMNS}, b.rules_version, b.observed_at
      FROM public.level_plans
      JOIN public.level_plan_batches b
        ON b.id = level_plans.batch_id AND b.market = level_plans.market
     WHERE level_plans.market = :market AND level_plans.symbol = :symbol
       AND b.cutoff_at <= :cutoff AND data_cutoff <= :cutoff
       AND b.observed_at <= :cutoff
       AND CASE WHEN current_setting('track_commit_timestamp') = 'on'
                THEN pg_xact_commit_timestamp(level_plans.xmin) <= :cutoff
                ELSE false END
     ORDER BY b.observed_at DESC, plan_version DESC
     LIMIT 1
    """
)


async def read_as_of(
    db: AsyncSession, market: str, symbol: str, cutoff: datetime
) -> dict[str, Any] | None:
    """Latest stored plan for this market and symbol known by the cutoff."""
    row = (
        await db.execute(_AS_OF, {"market": market, "symbol": symbol, "cutoff": cutoff})
    ).first()
    if row is None:
        return None
    return {
        **_plan(row),
        "market": market,
        "rules_version": row.rules_version,
        "observed_at": row.observed_at,
    }
