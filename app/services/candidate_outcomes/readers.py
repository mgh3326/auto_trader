"""SELECT-only reads behind candidate outcomes (hk 8468).

Every function runs inside the caller's read-only snapshot. Fill rows come from
``execution_ledger`` only through ``execution_ledger_in_effect()``; orders are
looked up by the plan id their own journal stored, never by symbol and date.
"""

from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import date, datetime
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.execution_ledger import ExecutionLedger, execution_ledger_in_effect
from app.services.candidate_outcomes.horizons import FillBars
from app.services.candidate_outcomes.records import OrderKey, row_key
from app.services.level_plans.outcomes import Minute, OutcomeMarket
from app.services.level_plans.vocabulary import live_batch_predicate

_ZONE: Mapping[str, str] = {
    "kr": "Asia/Seoul",
    "kr_nxt": "Asia/Seoul",
    "us": "America/New_York",
    "upbit": "UTC",
}

# The runs behind the plan batches the report's own cohort filters select.
_BATCH_RUNS = text(f"""
    SELECT DISTINCT b.params ->> 'scoring_run_id' AS run_id
      FROM public.level_plan_batches b
     WHERE b.market = :market AND b.cutoff_at <= :evaluated_at
       AND b.observed_at <= :evaluated_at
       AND {live_batch_predicate("b")}
       AND (CAST(:start_date AS date) IS NULL OR b.session_date >= :start_date)
       AND (CAST(:end_date AS date) IS NULL OR b.session_date <= :end_date)
       AND (CAST(:run_id AS text) IS NULL OR b.params ->> 'scoring_run_id' = :run_id)
       AND (CAST(:batch_id AS bigint) IS NULL OR b.id = :batch_id)
       AND (NOT :latest_only OR b.id = (
           SELECT recent.id FROM public.level_plan_batches recent
            WHERE recent.market = :market AND recent.cutoff_at <= :evaluated_at
              AND recent.observed_at <= :evaluated_at
              AND {live_batch_predicate("recent")}
            ORDER BY recent.observed_at DESC, recent.id DESC LIMIT 1
       ))
""")

# Runs named by a batch or the caller, plus (under a date filter) the scheduled
# runs of those market-local days, so a run that produced no plan still shows.
_RUNS = text("""
    SELECT id, session, cutoff_at, payload
      FROM review.candidate_scoring_runs
     WHERE market = :scoring_market
       AND cutoff_at <= :evaluated_at AND stored_at <= :evaluated_at
       AND (CAST(id AS text) = ANY(CAST(:run_ids AS text[]))
            OR (CAST(:dated AS boolean)
                AND coalesce(payload #>> '{trigger,kind}', 'schedule') <> 'change'
                AND (CAST(:start_date AS date) IS NULL
                     OR (cutoff_at AT TIME ZONE :zone)::date >= :start_date)
                AND (CAST(:end_date AS date) IS NULL
                     OR (cutoff_at AT TIME ZONE :zone)::date <= :end_date)))
     ORDER BY cutoff_at, id
     LIMIT :probe
""")

_PLANS = text("""
    SELECT p.id AS plan_id, b.id AS batch_id, p.plan_version, p.symbol, p.state,
           p.side, p.account_type, b.params ->> 'account' AS account,
           p.reason_code, p.mock_only, p.valid_until, p.buy_limit_price,
           p.sell_target_price, p.stop_price, p.quantity, p.rule_version,
           p.rationale_codes, p.inputs ->> 'scoring_row_kind' AS scoring_row_kind,
           p.inputs ->> 'scoring_run_id' AS scoring_run_id,
           b.observed_at AS batch_observed_at, b.cutoff_at AS batch_cutoff_at
      FROM public.level_plans p
      JOIN public.level_plan_batches b ON b.id = p.batch_id AND b.market = p.market
     WHERE p.market = :market
       AND p.inputs ->> 'scoring_run_id' = ANY(CAST(:run_ids AS text[]))
       AND b.observed_at <= :evaluated_at AND p.created_at <= :evaluated_at
     ORDER BY p.id
""")

_PLAN_RUNS = text("""
    SELECT DISTINCT b.params ->> 'scoring_run_id' AS run_id
      FROM public.level_plan_batches b
     WHERE b.market = :market AND b.observed_at <= :evaluated_at
       AND b.params ->> 'scoring_run_id' = ANY(CAST(:run_ids AS text[]))
""")

_SIBLINGS = text("""
    SELECT s.id, s.symbol, s.plan_version
      FROM public.level_plans s
     WHERE s.market = :market AND s.created_at <= :evaluated_at
       AND (s.symbol, s.plan_version) IN (
           SELECT p.symbol, p.plan_version FROM public.level_plans p
            WHERE p.id = ANY(CAST(:plan_ids AS bigint[])))
""")

_MOCK_LEGS = text("""
    SELECT id, strategy_id, venue, symbol, side, qty, status, opened_at,
           entry_price, broker_order_id, meta
      FROM review.mock_strategy_orders
     WHERE meta ->> 'executor' = 'level_plan_mock' AND meta ->> 'leg' = 'entry'
       AND meta ->> 'plan_id' = ANY(CAST(:plan_ids AS text[]))
     ORDER BY id
""")

_INTENT_CHILDREN = text("""
    SELECT i.id AS intent_id, i.account, i.side, i.symbol, i.level_plan_id,
           i.level_plan_leg, i.created_at AS issued_at, c.id AS child_id, c.action,
           c.state, c.refusal_reason, c.broker_order_id, c.idempotency_key,
           coalesce(c.quantity_decimal, c.quantity) AS quantity,
           c.created_at AS requested_at
      FROM review.execution_intents i
      LEFT JOIN review.execution_child_requests c
        ON c.intent_id = i.id AND c.action = 'submit'
       AND c.created_at <= :evaluated_at
     WHERE i.level_plan_id = ANY(CAST(:plan_ids AS bigint[]))
       AND i.created_at <= :evaluated_at
     ORDER BY i.id, c.id
""")

_KIS_MOCK_LEDGER = text("""
    SELECT correlation_id, order_no, status, lifecycle_state, response_code,
           last_reconcile_detail, reconciled_at
      FROM review.kis_mock_order_ledger
     WHERE correlation_id = ANY(CAST(:correlations AS text[]))
""")

_KIS_LIVE_LEDGER = text("""
    SELECT ltrim(order_no, '0') AS order_number, symbol, side, status, filled_qty,
           avg_fill_price, response_code, reconciled_at,
           (trade_date AT TIME ZONE 'Asia/Seoul')::date AS order_day
      FROM review.kis_live_order_ledger
     WHERE ltrim(order_no, '0') = ANY(CAST(:numbers AS text[]))
""")

_TOSS_LEDGER = text("""
    SELECT broker_order_id, symbol, side, status, filled_qty, avg_fill_price,
           response_code, reconciled_at, requires_manual_review
      FROM review.toss_live_order_ledger
     WHERE operation_kind = 'place'
       AND broker_order_id = ANY(CAST(:order_ids AS text[]))
""")

_UPBIT_PILOT = text("""
    SELECT id, event FROM public.upbit_execution_pilot_events
     WHERE occurred_at <= :evaluated_at
       AND event ->> 'key' IN (
           SELECT c.event ->> 'key' FROM public.upbit_execution_pilot_events c
            WHERE c.event ->> 'kind' = 'claim'
              AND c.event ->> 'level_plan_id' = ANY(CAST(:plan_ids AS text[])))
     ORDER BY id
""")

_NXT_PILOT = text("""
    SELECT seq, signal_id, kind, at, payload FROM review.kis_live_p2_nxt_events
     WHERE at <= :evaluated_at
       AND signal_id IN (
           SELECT c.signal_id FROM review.kis_live_p2_nxt_events c
            WHERE c.kind = 'claim'
              AND c.payload ->> 'level_plan_id' = ANY(CAST(:plan_ids AS text[])))
     ORDER BY seq
""")

_LIVE_STRATEGIES = text("""
    SELECT strategy_id FROM public.strategy_registry_current
     WHERE stage = 'live' AND :market = ANY(markets)
""")

_KR_FILL_BARS = text("""
    SELECT c.time_utc AS start, c.retrieved_at AS received_at,
           coalesce(r.low, c.low) AS low, coalesce(r.high, c.high) AS high,
           coalesce(r.close, c.close) AS close,
           coalesce(r.volume, c.volume) AS volume
      FROM research.kr_candles_1m c
      LEFT JOIN research.kr_auction_minute_revisions r
        ON (r.symbol, r.venue, r.time_utc) = (c.symbol, c.venue, c.time_utc)
       AND r.revised_at <= :evaluated_at
     WHERE c.symbol = :symbol AND c.venue = :venue
       AND c.time_utc >= :start AND c.time_utc <= :end
       AND c.retrieved_at <= :evaluated_at
       AND c.batch_id NOT ILIKE '%backfill%' AND c.batch_id NOT ILIKE 'promote-%'
     ORDER BY c.time_utc
""")

_US_LISTING = text("""
    SELECT exchange FROM public.us_symbol_universe
     WHERE symbol = :symbol AND is_active
       AND created_at <= :cutoff_at AND updated_at <= :cutoff_at
       AND exchange IN ('NASD', 'NYSE', 'AMEX')
""")

_US_FILL_BARS = text("""
    SELECT c.time_utc AS start, c.retrieved_at AS received_at,
           c.low, c.high, c.close, c.volume
      FROM research.us_candles_1m c
     WHERE c.symbol = :symbol AND c.venue = :venue
       AND c.session_segment IN ('US_PRE', 'US_REGULAR', 'US_POST')
       AND c.time_utc >= :start AND c.time_utc <= :end
       AND c.retrieved_at <= :evaluated_at
       AND c.batch_id NOT ILIKE '%backfill%' AND c.batch_id NOT ILIKE 'promote-%'
     ORDER BY c.time_utc
""")

_UPBIT_FILL_BARS = text("""
    SELECT c.time AS start,
           greatest(c.ingested_at, coalesce(c.source_event_at, c.ingested_at))
               AS received_at,
           c.low, c.high, c.close, c.base_volume AS volume
      FROM public.crypto_instruments i
      JOIN public.crypto_candles_1m c ON c.instrument_id = i.id
     WHERE i.venue = 'upbit' AND i.product = 'spot' AND i.venue_symbol = :symbol
       AND c.time >= :start AND c.time <= :end
       AND greatest(c.ingested_at, coalesce(c.source_event_at, c.ingested_at))
           <= :evaluated_at
       AND c.is_closed AND c.base_volume > 0
     ORDER BY c.time
""")

_UPBIT_COVERAGE = text("""
    SELECT upper(segment) AS covered_until
      FROM unnest((
          SELECT range_agg(tstzrange(k.covered_from, k.covered_until, '[)'))
            FROM public.upbit_minute_collection_coverage k
           WHERE k.market = :symbol AND k.completed_at <= :evaluated_at
             AND k.covered_until > :start
      )) AS segments(segment)
     WHERE segment @> CAST(:start AS timestamptz)
""")


async def _rows(db: AsyncSession, statement, params: Mapping[str, Any]) -> list:
    return list((await db.execute(statement, dict(params))).mappings().all())


async def read_batch_run_ids(
    db: AsyncSession,
    market: OutcomeMarket,
    evaluated_at: datetime,
    *,
    start_date: date | None,
    end_date: date | None,
    run_id: str | None,
    batch_id: int | None,
) -> set[str]:
    rows = await _rows(
        db,
        _BATCH_RUNS,
        {
            "market": market,
            "evaluated_at": evaluated_at,
            "start_date": start_date,
            "end_date": end_date,
            "run_id": run_id,
            "batch_id": batch_id,
            "latest_only": start_date is None
            and end_date is None
            and run_id is None
            and batch_id is None,
        },
    )
    return {row["run_id"] for row in rows if row["run_id"]}


async def read_runs(
    db: AsyncSession,
    market: OutcomeMarket,
    scoring_market: str,
    evaluated_at: datetime,
    *,
    run_ids: Collection[str],
    start_date: date | None,
    end_date: date | None,
    dated: bool,
    probe: int,
) -> list:
    return await _rows(
        db,
        _RUNS,
        {
            "scoring_market": scoring_market,
            "evaluated_at": evaluated_at,
            "run_ids": sorted(run_ids),
            "dated": dated,
            "start_date": start_date,
            "end_date": end_date,
            "zone": _ZONE[market],
            "probe": probe,
        },
    )


async def read_plans(db: AsyncSession, market, run_ids, evaluated_at) -> list:
    return await _rows(
        db,
        _PLANS,
        {"market": market, "run_ids": sorted(run_ids), "evaluated_at": evaluated_at},
    )


async def read_planned_runs(db: AsyncSession, market, run_ids, evaluated_at) -> set:
    rows = await _rows(
        db,
        _PLAN_RUNS,
        {"market": market, "run_ids": sorted(run_ids), "evaluated_at": evaluated_at},
    )
    return {row["run_id"] for row in rows}


async def read_siblings(db: AsyncSession, market, plan_ids, evaluated_at) -> list:
    return await _rows(
        db,
        _SIBLINGS,
        {"market": market, "plan_ids": list(plan_ids), "evaluated_at": evaluated_at},
    )


async def read_mock_legs(db: AsyncSession, plan_ids: Iterable[int]) -> list:
    return await _rows(db, _MOCK_LEGS, {"plan_ids": [str(i) for i in plan_ids]})


async def read_intent_children(db: AsyncSession, plan_ids, evaluated_at) -> list:
    return await _rows(
        db,
        _INTENT_CHILDREN,
        {"plan_ids": list(plan_ids), "evaluated_at": evaluated_at},
    )


async def read_kis_mock_ledger(db: AsyncSession, correlations) -> list:
    return await _rows(db, _KIS_MOCK_LEDGER, {"correlations": sorted(correlations)})


async def read_kis_live_ledger(db: AsyncSession, numbers) -> list:
    return await _rows(db, _KIS_LIVE_LEDGER, {"numbers": sorted(numbers)})


async def read_toss_ledger(db: AsyncSession, order_ids) -> list:
    return await _rows(db, _TOSS_LEDGER, {"order_ids": sorted(order_ids)})


async def read_ledger_fills(
    db: AsyncSession, keys: Collection[OrderKey], evaluated_at: datetime
) -> dict[OrderKey, list]:
    """In-effect execution-ledger rows of exactly the given order identities."""
    if not keys:
        return {}
    statement = (
        select(ExecutionLedger)
        .where(
            execution_ledger_in_effect(),
            ExecutionLedger.broker.in_(sorted({key.broker for key in keys})),
            func.ltrim(ExecutionLedger.broker_order_id, "0").in_(
                sorted({key.order_no for key in keys})
            ),
            ExecutionLedger.filled_at <= evaluated_at,
        )
        .order_by(ExecutionLedger.filled_at, ExecutionLedger.id)
    )
    found: dict[OrderKey, list] = {}
    for row in (await db.execute(statement)).scalars().all():
        key = row_key(row)
        if key in keys:
            found.setdefault(key, []).append(row)
    return found


async def read_upbit_pilot(db: AsyncSession, plan_ids, evaluated_at) -> list:
    rows = await _rows(
        db,
        _UPBIT_PILOT,
        {"plan_ids": [str(i) for i in plan_ids], "evaluated_at": evaluated_at},
    )
    return [(row["id"], row["event"]) for row in rows]


async def read_nxt_pilot(db: AsyncSession, plan_ids, evaluated_at) -> list:
    rows = await _rows(
        db,
        _NXT_PILOT,
        {"plan_ids": [str(i) for i in plan_ids], "evaluated_at": evaluated_at},
    )
    return [
        (row["seq"], row["signal_id"], row["kind"], row["at"], row["payload"])
        for row in rows
    ]


async def read_live_strategies(db: AsyncSession, market: str) -> set[str]:
    """Strategies the registry has ``live`` for ``kr`` or ``us``."""
    rows = await _rows(db, _LIVE_STRATEGIES, {"market": market})
    return {row["strategy_id"] for row in rows}


def _minutes(rows: Sequence[Mapping[str, Any]]) -> list[Minute]:
    return [
        Minute(
            row["start"],
            row["received_at"],
            row["low"],
            row["high"],
            row["close"],
            0 if row["volume"] is None else row["volume"],
        )
        for row in rows
    ]


async def read_fill_bars(
    db: AsyncSession,
    market: OutcomeMarket,
    symbol: str,
    *,
    start: datetime,
    end: datetime,
    cutoff_at: datetime,
    evaluated_at: datetime,
) -> FillBars:
    """Stored minutes between a fill and the end of its session."""
    params: dict[str, Any] = {
        "symbol": symbol,
        "start": start,
        "end": end,
        "evaluated_at": evaluated_at,
    }
    if market in ("kr", "kr_nxt"):
        venue = "NTX" if market == "kr_nxt" else "KRX"
        return FillBars(
            _minutes(await _rows(db, _KR_FILL_BARS, params | {"venue": venue}))
        )
    if market == "us":
        listing = await _rows(
            db, _US_LISTING, {"symbol": symbol, "cutoff_at": cutoff_at}
        )
        if len(listing) != 1:
            return FillBars(unavailable="listing_venue_unproven")
        venue = listing[0]["exchange"]
        return FillBars(
            _minutes(await _rows(db, _US_FILL_BARS, params | {"venue": venue}))
        )
    bars = _minutes(await _rows(db, _UPBIT_FILL_BARS, params))
    coverage = await _rows(db, _UPBIT_COVERAGE, params)
    return FillBars(bars, coverage[0]["covered_until"] if coverage else None)
