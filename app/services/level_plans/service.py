"""Read side of level plans: the current batch per market (hk 7464)."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.level_plans import v2
from app.services.level_plans.vocabulary import live_batch_predicate

__all__ = [
    "read_as_of",
    "read_current",
    "read_current_v2",
    "read_derived_for_run",
    "read_batch_v2",
    "read_plan_v2",
    "read_row_kinds",
]

_BATCH = text(
    f"""
    SELECT id, market, observed_at, cutoff_at, session_date, rules_version,
           params, watchlist_state, warnings, plan_count
      FROM public.level_plan_batches
     WHERE market = :market AND {live_batch_predicate()}
     ORDER BY observed_at DESC, id DESC
     LIMIT 1
    """
)

_PLAN_COLUMNS = """symbol, plan_version, state, reason_code, rationale_codes,
           quote_currency, buy_limit_price, buy_max_price, quantity, notional,
           sell_target_price, stop_price, invalidation_price, valid_until,
           budget, budget_source, data_cutoff, last_bar_at, mock_only, atr,
           support_price, resistance_price, reason_detail, input_sha256"""

# hk 8024: the v1 shape is a buy-zone shape with no ``side``. A held position's
# reduce row has no buy zone, so every v1 read (the batch rows, the plans derived
# from a scoring run, the point-in-time plan) leaves it out: a v1 consumer must not
# see an active row with a null buy limit. The v2 read serves it.
_ROWS = text(
    f"""
    SELECT {_PLAN_COLUMNS}
      FROM public.level_plans
     WHERE batch_id = :batch_id
       AND side IS DISTINCT FROM 'reduce'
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


_AS_OF = text(
    f"""
    SELECT {_PLAN_COLUMNS}, b.rules_version, b.observed_at
      FROM public.level_plans
      JOIN public.level_plan_batches b
        ON b.id = level_plans.batch_id AND b.market = level_plans.market
     WHERE level_plans.market = :market AND level_plans.symbol = :symbol
       AND level_plans.side IS DISTINCT FROM 'reduce'
       AND b.cutoff_at <= :cutoff AND data_cutoff <= :cutoff
       AND b.observed_at <= :cutoff
       AND {live_batch_predicate("b")}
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


# ---------------------------------------------------------------------------
# Read API v2 (hk 8002). Additive: ``read_current`` and its payload are untouched.
# ---------------------------------------------------------------------------

#: Every column is qualified: the run-derived read (hk 8541) joins
#: ``level_plan_batches``, which also has an ``id``, so a bare ``id`` in that
#: select list is ambiguous (SQLSTATE 42702) for every plan market.
_V2_PLAN_COLUMNS = """level_plans.id, level_plans.batch_id, level_plans.symbol,
           level_plans.plan_version, level_plans.state, level_plans.reason_code,
           level_plans.rationale_codes, level_plans.quote_currency,
           level_plans.quantity, level_plans.notional,
           level_plans.sell_target_price, level_plans.stop_price,
           level_plans.invalidation_price, level_plans.valid_until,
           level_plans.budget, level_plans.budget_source, level_plans.data_cutoff,
           level_plans.last_bar_at, level_plans.mock_only, level_plans.atr,
           level_plans.support_price, level_plans.resistance_price,
           level_plans.reason_detail, level_plans.input_sha256,
           level_plans.buy_limit_price, level_plans.buy_max_price,
           COALESCE(CAST(level_plans.scoring_run_id AS text),
                    level_plans.inputs->>'scoring_run_id')
               AS scoring_run_id,
           level_plans.session, level_plans.venue, level_plans.account_type,
           level_plans.side, level_plans.rule_version, level_plans.horizon,
           level_plans.trigger_kind, level_plans.trigger_params,
           level_plans.price_method, level_plans.price_lower,
           level_plans.price_upper, level_plans.price_params,
           level_plans.judgement, level_plans.thesis_state,
           level_plans.next_review_date,
           level_plans.inputs->>'scoring_board' AS scoring_board,
           CAST(level_plans.inputs->>'scoring_rank' AS integer) AS scoring_rank,
           level_plans.inputs->>'scoring_score' AS scoring_score,
           level_plans.inputs->'held' AS held"""

_ROWS_V2 = text(
    f"""
    SELECT {_V2_PLAN_COLUMNS}
      FROM public.level_plans
     WHERE batch_id = :batch_id
       AND (CAST(:state AS text) IS NULL OR state = CAST(:state AS text))
       AND (CAST(:symbol AS text) IS NULL OR symbol = CAST(:symbol AS text))
     ORDER BY symbol
    """
)


async def read_current_v2(
    db: AsyncSession,
    market: str,
    *,
    state: str | None = None,
    symbol: str | None = None,
) -> dict[str, Any] | None:
    """Newest batch for ``market`` in the v2 shape, or ``None``.

    A row stored before v2 has no stored v2 columns; its fields are derived by
    :func:`app.services.level_plans.v2.derive` from the values it does store, and
    the row says so in ``v2_source``.
    """
    batch = (await db.execute(_BATCH, {"market": market})).first()
    if batch is None:
        return None
    return await _payload_v2(db, batch, state=state, symbol=symbol)


async def read_batch_v2(db: AsyncSession, batch_id: int) -> dict[str, Any] | None:
    """One stored batch by id in the v2 shape, or ``None`` (hk 9129).

    A batch is append-only, so a consumer that was handed a batch id reads the
    same rows whatever another producer stores afterwards.
    """
    batch = (await db.execute(_BATCH_BY_ID, {"batch_id": batch_id})).first()
    if batch is None:
        return None
    return await _payload_v2(db, batch, state=None, symbol=None)


_ROW_KINDS = text(
    """
    SELECT id, inputs->>'scoring_row_kind' AS scoring_row_kind
      FROM public.level_plans
     WHERE batch_id = :batch_id
    """
)


async def read_row_kinds(db: AsyncSession, batch_id: int) -> dict[int, str]:
    """``plan_id -> inputs.scoring_row_kind`` of one batch (hk 8546).

    The v2 payload does not carry it; rows without a kind are left out.
    """
    rows = (await db.execute(_ROW_KINDS, {"batch_id": batch_id})).all()
    return {row.id: row.scoring_row_kind for row in rows if row.scoring_row_kind}


_SELL_BOARD = text(
    """
    SELECT item->>'symbol' AS symbol
      FROM review.candidate_scoring_runs AS run
     CROSS JOIN LATERAL jsonb_array_elements(run.payload->'sell') AS item
     WHERE run.id = CAST(:run_id AS uuid)
    """
)


async def read_sell_board_symbols(db: AsyncSession, run_id: str) -> frozenset[str]:
    """The symbols on one stored scoring run's sell board (hk 8580)."""
    rows = (await db.execute(_SELL_BOARD, {"run_id": run_id})).all()
    return frozenset(row.symbol for row in rows if row.symbol)


#: The mock-account plan set (hk 8051) is stored under the same market as the live
#: batch, so it is read by its own key rather than by "newest batch of the market".
_ACCOUNT_BATCH = text(
    """
    SELECT id, market, observed_at, cutoff_at, session_date, rules_version,
           params, watchlist_state, warnings, plan_count
      FROM public.level_plan_batches
     WHERE market = :market AND params ->> 'account' = :account
     ORDER BY observed_at DESC, id DESC
     LIMIT 1
    """
)


async def read_account_v2(
    db: AsyncSession,
    market: str,
    account: str,
    *,
    state: str | None = None,
    symbol: str | None = None,
) -> dict[str, Any] | None:
    """Newest plan batch built for ``account`` (``params.account``), or ``None``.

    The KIS mock executor reads its plans here: the same market's live batch is
    never its plan set, and its rows are ``account_type=mock``.
    """
    if not account:
        raise ValueError("account required")
    batch = (
        await db.execute(_ACCOUNT_BATCH, {"market": market, "account": account})
    ).first()
    if batch is None:
        return None
    return await _payload_v2(db, batch, state=state, symbol=symbol)


_PLAN_BY_ID = text(
    f"""
    SELECT {_V2_PLAN_COLUMNS}, market
      FROM public.level_plans
     WHERE id = :plan_id
    """
)

_BATCH_BY_ID = text(
    """
    SELECT id, market, observed_at, cutoff_at, session_date, rules_version,
           params, watchlist_state, warnings, plan_count
      FROM public.level_plan_batches
     WHERE id = :batch_id
    """
)

#: Newest version stored for the symbol: active or watch, any batch (the same
#: rule the E1 level plan issuer supersedes by).
_LATEST_VERSION = text(
    """
    SELECT max(plan_version) FROM public.level_plans
     WHERE market = :market AND symbol = :symbol
    """
)


async def read_plan_v2(db: AsyncSession, plan_id: int) -> dict[str, Any] | None:
    """One stored plan row by id in the v2 shape, or ``None`` (hk 8471).

    Returns ``{"market", "batch_account", "latest_version", "plan"}`` where
    ``batch_account`` is the account of an account-scoped plan set (hk 8051) and
    ``None`` for a normal batch.
    """
    row = (await db.execute(_PLAN_BY_ID, {"plan_id": plan_id})).first()
    if row is None:
        return None
    batch = (await db.execute(_BATCH_BY_ID, {"batch_id": row.batch_id})).first()
    if batch is None:
        return None
    latest = (
        await db.execute(_LATEST_VERSION, {"market": row.market, "symbol": row.symbol})
    ).scalar()
    return {
        "market": row.market,
        "batch_account": (batch.params or {}).get("account"),
        "latest_version": int(latest),
        "plan": _plan_v2(row, batch),
    }


async def _payload_v2(
    db: AsyncSession, batch, *, state: str | None, symbol: str | None
) -> dict[str, Any]:
    rows = (
        await db.execute(
            _ROWS_V2, {"batch_id": batch.id, "state": state, "symbol": symbol}
        )
    ).all()
    params = batch.params or {}
    return {
        "schema_version": "level-plans/v2",
        "market": batch.market,
        "batch_id": batch.id,
        "scoring_run_id": params.get("scoring_run_id"),
        "generated_at": _at(batch.observed_at),
        "cutoff_at": _at(batch.cutoff_at),
        "session_date": batch.session_date.isoformat(),
        "rules_version": batch.rules_version,
        "params": params,
        "watchlist_state": batch.watchlist_state,
        "warnings": list(batch.warnings or ()),
        "plan_count": batch.plan_count,
        "plans": [_plan_v2(row, batch) for row in rows],
    }


def _plan_v2(row, batch) -> dict[str, Any]:
    fields = _plan_fields(
        row,
        market=batch.market,
        cutoff_at=batch.cutoff_at,
        rules_version=batch.rules_version,
    )
    return {
        "plan_id": row.id,
        "batch_id": row.batch_id,
        "plan_version": row.plan_version,
        "scoring_run_id": row.scoring_run_id,
        # The scoring-board row this plan was built from, for ranking competing
        # triggers. Null for a plan that did not come from a scoring run.
        "scoring_board": row.scoring_board,
        "scoring_rank": row.scoring_rank,
        "scoring_score": row.scoring_score,
        "symbol": row.symbol,
        "state": row.state,
        "reason_code": row.reason_code,
        "rationale_codes": list(row.rationale_codes or ()),
        "quote_currency": row.quote_currency,
        "session": fields.session,
        "venue": fields.venue,
        "account_type": fields.account_type,
        "side": fields.side,
        "rule_version": fields.rule_version,
        "horizon": fields.horizon,
        "v2_source": "stored" if row.side is not None else "derived",
        "trigger": _trigger(fields),
        "order_price": _order_price(fields),
        "quantity": v2.plain(row.quantity),
        "notional": v2.plain(row.notional),
        "expiry": _at(row.valid_until),
        "invalidation_price": v2.plain(row.invalidation_price),
        "stop_price": v2.plain(row.stop_price),
        "sell_target_price": v2.plain(row.sell_target_price),
        "long_horizon": _long_horizon(fields),
        "mock_only": row.mock_only,
        "budget": v2.plain(row.budget),
        "budget_source": row.budget_source,
        "data_cutoff": _at(row.data_cutoff),
        "last_bar_at": _at(row.last_bar_at),
        "atr": v2.plain(row.atr),
        "support_price": v2.plain(row.support_price),
        "resistance_price": v2.plain(row.resistance_price),
        "reason_detail": row.reason_detail,
        # hk 8024: the basis, quantity and thesis of a held symbol's row.
        "held": row.held,
        "input_sha256": row.input_sha256,
    }


def _plan_fields(
    row, *, market: str, cutoff_at: datetime, rules_version: str
) -> v2.PlanV2:
    """The stored v2 fields, or the hk 8002 mapping for a row stored before v2."""
    if row.side is None:
        return v2.derive(
            market=market,
            state=row.state,
            buy_limit_price=row.buy_limit_price,
            buy_max_price=row.buy_max_price,
            mock_only=row.mock_only,
            cutoff_at=cutoff_at,
            rules_version=rules_version,
        )
    return v2.PlanV2(
        session=row.session,
        venue=row.venue,
        account_type=row.account_type,
        side=row.side,
        rule_version=row.rule_version,
        horizon=row.horizon,
        trigger_kind=row.trigger_kind,
        trigger_params=row.trigger_params,
        price_method=row.price_method,
        price_lower=row.price_lower,
        price_upper=row.price_upper,
        price_params=row.price_params,
        judgement=row.judgement,
        thesis_state=row.thesis_state,
        next_review_date=(
            None if row.next_review_date is None else row.next_review_date.isoformat()
        ),
    )


def _trigger(fields: v2.PlanV2) -> dict[str, Any] | None:
    if fields.trigger_kind is None:
        return None
    return {"kind": fields.trigger_kind, "params": fields.trigger_params}


def _order_price(fields: v2.PlanV2) -> dict[str, Any] | None:
    if fields.price_method is None:
        return None
    return {
        "method": fields.price_method,
        "lower_bound": v2.plain(fields.price_lower),
        "upper_bound": v2.plain(fields.price_upper),
        "params": fields.price_params,
    }


def _long_horizon(fields: v2.PlanV2) -> dict[str, Any] | None:
    if fields.horizon != "long":
        return None
    return {
        "judgement": fields.judgement,
        "thesis_state": fields.thesis_state,
        "next_review_date": fields.next_review_date,
    }


#: Every plan built from one candidate-scoring run (hk 7906), newest first per
#: (symbol, side) (hk 8541). The run id lives in the plan inputs, so these are a
#: derivation of the run, not point-in-time evidence for it. Both sides are read:
#: a run that re-planned a held symbol has a buy plan and a reduce plan for it,
#: and a sell board row may take only the latter.
_DERIVED = text(
    f"""
    SELECT {_V2_PLAN_COLUMNS},
           level_plans.inputs->>'scoring_row_kind' AS scoring_row_kind,
           level_plans.market, b.rules_version, b.observed_at,
           b.cutoff_at AS batch_cutoff_at
      FROM public.level_plans
      JOIN public.level_plan_batches b
        ON b.id = level_plans.batch_id AND b.market = level_plans.market
     WHERE level_plans.market = :market
       AND level_plans.inputs->>'scoring_run_id' = :run_id
       AND {live_batch_predicate("b")}
       AND level_plans.symbol IN :symbols
     ORDER BY level_plans.symbol, COALESCE(level_plans.side, 'buy'),
              b.observed_at DESC, level_plans.plan_version DESC
    """
).bindparams(bindparam("symbols", expanding=True))


async def read_derived_for_run(
    db: AsyncSession, market: str, run_id: str, symbols: list[str]
) -> list[dict[str, Any]]:
    """Plans built from ``run_id``, newest first per (symbol, side).

    Each plan is the v1 row shape plus the v2 fields (:func:`_derived_plan`), so
    the caller can give a buy row its buy plan and a sell row its reduce plan.
    """
    if not symbols:
        return []
    rows = (
        await db.execute(
            _DERIVED, {"market": market, "run_id": run_id, "symbols": symbols}
        )
    ).all()
    return [_derived_plan(row, market=market, run_id=run_id) for row in rows]


def _derived_plan(row, *, market: str, run_id: str) -> dict[str, Any]:
    """One plan built from a scoring run: the v1 row shape plus the v2 fields."""
    fields = _plan_fields(
        row,
        market=market,
        cutoff_at=row.batch_cutoff_at,
        rules_version=row.rules_version,
    )
    return {
        **_plan(row),
        "market": market,
        "rules_version": row.rules_version,
        "observed_at": row.observed_at,
        "scoring_run_id": run_id,
        "derived_after_cutoff": True,
        "plan_id": row.id,
        "batch_id": row.batch_id,
        "side": fields.side,
        "horizon": fields.horizon,
        # hk 8079: the buy row kind the plan took; absent before that key existed.
        "row_kind": row.scoring_row_kind,
        # hk 8594: the stored account type and the board row the plan was built
        # from. Null on a pre-v2 plan / a plan without a recorded board or kind.
        "account_type": row.account_type,
        "scoring_board": row.scoring_board,
        "scoring_row_kind": row.scoring_row_kind,
        "trigger": _trigger(fields),
        "order_price": _order_price(fields),
        "long_horizon": _long_horizon(fields),
        # hk 8024: the basis, quantity and thesis of a held symbol's reduce row.
        "held": row.held,
    }
