"""Read-only retrospective evaluation of level plans against observed minutes."""

from collections import Counter, defaultdict
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from statistics import median
from typing import Annotated, Literal, get_args
from uuid import UUID

from pydantic import BaseModel, Field, PlainSerializer, WithJsonSchema
from sqlalchemy import RowMapping, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.level_plans.continuity import continuous_until
from app.services.level_plans.vocabulary import live_batch_predicate

OutcomeMarket = Literal["kr", "kr_nxt", "us", "upbit"]
NoCancelOutcome = Literal[
    "not_evaluated",
    "excluded_unreconciled_close",
    "no_minute_bars",
    "pending",
    "not_touched",
    "expired_open",
    "stopped",
    "target_hit",
    "ambiguous_same_bar",
    "invalidated",
]
Outcome = Literal[NoCancelOutcome, "target_before_touch"]
_ONE_MINUTE = timedelta(minutes=1)
_UNOBSERVABLE = {"not_evaluated", "excluded_unreconciled_close", "no_minute_bars"}

#: An outcome the stored minutes cannot prove yet is ``pending`` with one of
#: these reasons. It is never a miss: the collector may simply not have covered
#: the minutes in question.
COVERAGE_UNPROVEN = "collection_coverage_unproven"
COVERAGE_GAP = "collection_gap"
PROVISIONAL_REASONS = frozenset({COVERAGE_UNPROVEN, COVERAGE_GAP})

MAX_COHORT_PLANS = 300
DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 100


class OutcomeCohortTooLarge(ValueError):
    """The date or run filters matched more plans than one report can evaluate."""


@dataclass(frozen=True)
class Minute:
    start: datetime
    received_at: datetime
    low: Decimal
    high: Decimal
    close: Decimal
    volume: Decimal


@dataclass(frozen=True)
class Levels:
    entry: Decimal
    target: Decimal
    stop: Decimal
    invalidation: Decimal
    valid_until: datetime


WireDecimal = Annotated[
    Decimal,
    PlainSerializer(
        lambda value: format(value, "f"), return_type=str, when_used="json"
    ),
    WithJsonSchema(
        {"type": "string", "pattern": r"^-?[0-9]+(\.[0-9]+)?$"}, mode="serialization"
    ),
]


class NetReturn(BaseModel):
    cost_10bp: WireDecimal | None
    cost_25bp: WireDecimal | None


class NoCancelResult(BaseModel):
    outcome: NoCancelOutcome
    reason: str | None
    touched_at: datetime | None
    exit_at: datetime | None
    gross_return: WireDecimal | None
    net_return: NetReturn


class Result(BaseModel):
    outcome: Outcome
    reason: str | None = None
    touched_at: datetime | None = None
    touch_label: Literal["touch, not a fill"] | None = None
    exit_at: datetime | None = None
    entry_reference: WireDecimal | None = None
    exit_reference: WireDecimal | None = None
    gross_return: WireDecimal | None = None
    net_return_10bp: WireDecimal | None = None
    net_return_25bp: WireDecimal | None = None
    mfe_pct: WireDecimal | None = None
    mae_pct: WireDecimal | None = None
    target_first_at: datetime | None = None
    if_not_cancelled: NoCancelResult | None = None


class OutcomeRow(Result):
    plan_id: int
    market: OutcomeMarket
    symbol: str
    cutoff_at: datetime
    valid_until: datetime | None
    mock_only: bool
    scoring_run_id: UUID | None
    board: str | None
    rank: int | None


RankBucket = Literal["1-5", "6-10", "11-20", "21+"]


class OutcomeGroup(BaseModel):
    market: OutcomeMarket
    board: str
    rank_bucket: RankBucket
    counts: dict[Outcome, int]
    touch_rate: WireDecimal | None
    target_first_rate: WireDecimal | None
    mean_net_return_10bp: WireDecimal | None
    mean_net_return_25bp: WireDecimal | None
    mean_mfe_pct: WireDecimal | None
    mean_mae_pct: WireDecimal | None


class TargetFirstComparison(BaseModel):
    market: OutcomeMarket
    board: str | None
    target_before_touch_count: int
    later_touched_count: int
    late_touch_outcomes: dict[NoCancelOutcome, int]
    mean_net_return: NetReturn
    median_net_return: NetReturn
    cancelled_net_return: WireDecimal


class OutcomeReport(BaseModel):
    evaluated_at: datetime
    #: The one batch every row belongs to, or null when the cohort spans several
    #: batches (or is empty). Send it back with ``evaluated_at`` to read the next
    #: page from the same cohort.
    batch_id: int | None = None
    rows: list[OutcomeRow]
    total: int = 0
    next_offset: int | None = None
    aggregate: list[OutcomeGroup]
    target_first_comparison: list[TargetFirstComparison] = Field(default_factory=list)


def _floor_minute(moment: datetime) -> datetime:
    return moment.replace(second=0, microsecond=0)


def evaluate(
    levels: Levels | None,
    bars: Iterable[Minute],
    *,
    cutoff_at: datetime,
    evaluated_at: datetime,
    covered_until: datetime | None,
    watch_reason: str | None = None,
    unreconciled_close: bool = False,
    buy_plan: bool = True,
) -> Result:
    """Apply the first-event rules to minutes in chronological order.

    ``covered_until`` is the instant through which the collector is proven to have
    covered every minute continuously, starting at the first minute at or after
    ``cutoff_at`` (``None`` when nothing is proven). A minute that closes after it
    cannot be the first event, because an earlier one may sit in the uncovered
    stretch. A result with no event, open or expired, needs the proof to reach the
    evaluation or the expiry; otherwise it is ``pending`` with a coverage reason.
    """
    if levels is None:
        return Result(outcome="not_evaluated", reason=watch_reason)
    if unreconciled_close:
        return Result(outcome="excluded_unreconciled_close")
    end = min(levels.valid_until, evaluated_at)
    proof_end = None if covered_until is None else min(end, covered_until)
    touched_at = None
    target_first_at = None
    last_close = None
    highest = lowest = None
    has_bars = False
    outcome: NoCancelOutcome = "pending"
    reason = None
    exit_at = exit_reference = None
    for bar in bars:
        closed_at = bar.start + _ONE_MINUTE
        if (
            bar.start < cutoff_at
            or closed_at > end
            or bar.received_at > evaluated_at
            or bar.volume <= 0
        ):
            continue
        has_bars = True
        if proof_end is None or closed_at > proof_end:
            break
        if touched_at is None:
            if bar.low <= levels.entry:
                touched_at = bar.start
                if closed_at < levels.valid_until:
                    last_close = bar.close
            elif buy_plan and target_first_at is None and bar.high >= levels.target:
                target_first_at = bar.start
            continue
        if closed_at < levels.valid_until:
            last_close = bar.close
        highest = max(levels.entry if highest is None else highest, bar.high)
        lowest = min(levels.entry if lowest is None else lowest, bar.low)
        stopped = bar.low <= levels.stop
        target = bar.high >= levels.target
        if stopped and target:
            outcome = "ambiguous_same_bar"
        elif stopped:
            outcome, exit_reference = "stopped", levels.stop
        elif target:
            outcome, exit_reference = "target_hit", levels.target
        elif bar.close < levels.invalidation:
            outcome, exit_reference = "invalidated", bar.close
        else:
            continue
        exit_at = bar.start
        break
    if not has_bars:
        return Result(outcome="no_minute_bars")
    if outcome == "pending":
        # No event in the proven stretch. The result stands only if the proof
        # reaches the evaluation (or the expiry, whichever comes first): minutes
        # after it may hold an event, or a touch, that nothing has recorded.
        proven_through_end = (
            covered_until is not None and covered_until >= _floor_minute(end)
        )
        if not proven_through_end:
            reason = COVERAGE_UNPROVEN if covered_until is None else COVERAGE_GAP
        elif evaluated_at >= levels.valid_until:
            if touched_at is None:
                outcome = "not_touched"
            else:
                outcome, exit_at, exit_reference = (
                    "expired_open",
                    levels.valid_until,
                    last_close,
                )
    gross = (
        None
        if exit_reference is None
        else (exit_reference - levels.entry) / levels.entry
    )
    net_10bp = None if gross is None else gross - Decimal("0.001")
    net_25bp = None if gross is None else gross - Decimal("0.0025")
    if target_first_at is not None:
        return Result(
            outcome="target_before_touch",
            target_first_at=target_first_at,
            if_not_cancelled=NoCancelResult(
                outcome=outcome,
                reason=reason,
                touched_at=touched_at,
                exit_at=exit_at,
                gross_return=gross,
                net_return=NetReturn(cost_10bp=net_10bp, cost_25bp=net_25bp),
            ),
        )
    return Result(
        outcome=outcome,
        reason=reason,
        touched_at=touched_at,
        exit_at=exit_at,
        touch_label=None if touched_at is None else "touch, not a fill",
        entry_reference=None if touched_at is None else levels.entry,
        exit_reference=exit_reference,
        gross_return=gross,
        net_return_10bp=net_10bp,
        net_return_25bp=net_25bp,
        mfe_pct=None
        if highest is None
        else (highest - levels.entry) / levels.entry * 100,
        mae_pct=None
        if lowest is None
        else (lowest - levels.entry) / levels.entry * 100,
    )


def _bucket(rank: int) -> RankBucket:
    if rank <= 5:
        return "1-5"
    if rank <= 10:
        return "6-10"
    if rank <= 20:
        return "11-20"
    return "21+"


def _mean(values: Iterable[Decimal | None]) -> Decimal | None:
    known = [value for value in values if value is not None]
    return sum(known, Decimal(0)) / len(known) if known else None


def _provisional(row: Result) -> bool:
    return row.outcome == "pending" and row.reason in PROVISIONAL_REASONS


def aggregate(rows: Iterable[OutcomeRow]) -> list[OutcomeGroup]:
    grouped: dict[tuple[OutcomeMarket, str, RankBucket], list[OutcomeRow]] = (
        defaultdict(list)
    )
    for row in rows:
        if row.board is not None and row.rank is not None and row.rank > 0:
            grouped[row.market, row.board, _bucket(row.rank)].append(row)
    groups = []
    for market, board, bucket in sorted(
        grouped, key=lambda key: (key[0], key[1], get_args(RankBucket).index(key[2]))
    ):
        members = grouped[market, board, bucket]
        counts = Counter(row.outcome for row in members)
        # A provisional row is unproven, not a miss: leave it out of every rate
        # and mean, but keep it visible in the counts.
        settled = [
            row
            for row in members
            if not _provisional(row) and row.outcome != "target_before_touch"
        ]
        evaluated = sum(row.outcome not in _UNOBSERVABLE for row in settled)
        touched = sum(row.touched_at is not None for row in settled)
        groups.append(
            OutcomeGroup(
                market=market,
                board=board,
                rank_bucket=bucket,
                counts=dict(counts),
                touch_rate=Decimal(touched) / evaluated if evaluated else None,
                target_first_rate=Decimal(counts["target_hit"]) / touched
                if touched
                else None,
                mean_net_return_10bp=_mean(row.net_return_10bp for row in settled),
                mean_net_return_25bp=_mean(row.net_return_25bp for row in settled),
                mean_mfe_pct=_mean(row.mfe_pct for row in settled),
                mean_mae_pct=_mean(row.mae_pct for row in settled),
            )
        )
    return groups


def compare_target_first(rows: Iterable[OutcomeRow]) -> list[TargetFirstComparison]:
    grouped: dict[tuple[OutcomeMarket, str | None], list[NoCancelResult]] = defaultdict(
        list
    )
    for row in rows:
        if row.if_not_cancelled is not None:
            grouped[row.market, row.board].append(row.if_not_cancelled)

    comparisons = []
    for market, board in sorted(
        grouped, key=lambda key: (key[0], key[1] is None, key[1] or "")
    ):
        cases = grouped[market, board]
        touched = [case for case in cases if case.touched_at is not None]
        returns_10bp = [
            case.net_return.cost_10bp
            for case in touched
            if case.net_return.cost_10bp is not None
        ]
        returns_25bp = [
            case.net_return.cost_25bp
            for case in touched
            if case.net_return.cost_25bp is not None
        ]
        comparisons.append(
            TargetFirstComparison(
                market=market,
                board=board,
                target_before_touch_count=len(cases),
                later_touched_count=len(touched),
                late_touch_outcomes=dict(Counter(case.outcome for case in touched)),
                mean_net_return=NetReturn(
                    cost_10bp=_mean(returns_10bp), cost_25bp=_mean(returns_25bp)
                ),
                median_net_return=NetReturn(
                    cost_10bp=median(returns_10bp) if returns_10bp else None,
                    cost_25bp=median(returns_25bp) if returns_25bp else None,
                ),
                cancelled_net_return=Decimal(0),
            )
        )
    return comparisons


_KR_BARS = """
    SELECT c.time AS start, c.retrieved_at AS received_at,
           coalesce(r.low, c.low) AS low, coalesce(r.high, c.high) AS high,
           coalesce(r.close, c.close) AS close, coalesce(r.volume, c.volume) AS volume
    FROM public.kr_candles_1m_evidence c
    LEFT JOIN research.kr_auction_minute_revisions r
      ON (r.symbol, r.venue, r.time_utc) = (c.symbol, c.venue, c.time)
     AND r.revised_at <= :evaluated_at
    WHERE c.symbol = p.symbol AND c.venue = :venue
      AND c.session_segment = ANY(CAST(:segments AS text[]))
      AND c.time >= p.cutoff_at AND c.time <= p.last_minute
      AND c.retrieved_at <= :evaluated_at
      AND c.batch_id NOT ILIKE '%backfill%' AND c.batch_id NOT ILIKE 'promote-%'
"""
_US_BARS = """
    SELECT c.time AS start, c.retrieved_at AS received_at,
           c.low, c.high, c.close, c.volume
    FROM public.us_candles_1m_evidence c
    WHERE c.symbol = p.symbol AND c.exchange = p.listing_venue
      AND c.session_segment = 'US_REGULAR' AND c.time >= p.cutoff_at
      AND c.time <= p.last_minute AND c.retrieved_at <= :evaluated_at
      AND c.batch_id NOT ILIKE '%backfill%' AND c.batch_id NOT ILIKE 'promote-%'
"""
_UPBIT_BARS = """
    SELECT c.time AS start,
           greatest(c.ingested_at, coalesce(c.source_event_at, c.ingested_at))
               AS received_at,
           c.low, c.high, c.close, c.base_volume AS volume
    FROM public.crypto_instruments i
    JOIN public.crypto_candles_1m c ON c.instrument_id = i.id
    WHERE i.venue = 'upbit' AND i.product = 'spot' AND i.venue_symbol = p.symbol
      AND c.time >= p.cutoff_at AND c.time <= p.last_minute
      AND greatest(c.ingested_at, coalesce(c.source_event_at, c.ingested_at))
          <= :evaluated_at
      AND c.is_closed AND c.base_volume > 0
"""
_OFFICIAL_JOIN = """
    LEFT JOIN public.krx_official_daily o ON o.symbol = p.symbol
     AND o.session_date = (CAST(p.inputs #>> '{bars,last_at}' AS timestamptz)
                           AT TIME ZONE 'Asia/Seoul')::date
     AND o.first_received_at <= :evaluated_at
"""
# Upbit publishes the minute ranges it walked. Merge the ranges completed by the
# evaluation time and keep the one that contains the plan's first minute; its end
# is how far coverage is continuous. Only the fixed markets publish ranges, so any
# other Upbit symbol has no proof.
_WINDOW_START = """CASE WHEN date_trunc('minute', b.cutoff_at) = b.cutoff_at
                       THEN b.cutoff_at
                       ELSE date_trunc('minute', b.cutoff_at) + interval '1 minute'
                  END"""
_UPBIT_COVERAGE_JOIN = f"""
    LEFT JOIN LATERAL (
        SELECT upper(segment) AS covered_until
          FROM unnest((
              SELECT range_agg(tstzrange(k.covered_from, k.covered_until, '[)'))
                FROM public.upbit_minute_collection_coverage k
               WHERE k.market = p.symbol AND k.completed_at <= :evaluated_at
                 AND k.covered_until > {_WINDOW_START}
          )) AS segments(segment)
         WHERE segment @> {_WINDOW_START}
    ) coverage ON TRUE
"""
_UNRECONCILED = "o.close_price <> CAST(p.inputs #>> '{bars,last_close}' AS numeric)"


# A reduce row (a held position, hk 8024) has no buy zone to touch; it is not a
# plan this evaluation judges. With no explicit filters, use the newest observed
# batch for the market. A
# continuation names that batch (and the cutoff it was read at), so a batch stored
# since then cannot change what the next page reads.
_COHORT = text(f"""
    SELECT p.id
      FROM public.level_plan_batches b
      JOIN public.level_plans p ON p.batch_id = b.id AND p.market = b.market
     WHERE b.market = :market AND b.cutoff_at <= :evaluated_at
       AND b.observed_at <= :evaluated_at AND p.created_at <= :evaluated_at
       AND {live_batch_predicate("b")}
       AND p.side IS DISTINCT FROM 'reduce'
       AND (CAST(:start_date AS date) IS NULL OR b.session_date >= :start_date)
       AND (CAST(:end_date AS date) IS NULL OR b.session_date <= :end_date)
       AND (CAST(:run_id AS text) IS NULL OR p.inputs ->> 'scoring_run_id' = :run_id)
       AND (CAST(:batch_id AS bigint) IS NULL OR b.id = :batch_id)
       AND (NOT :latest_only OR b.id = (
           SELECT recent.id FROM public.level_plan_batches recent
            WHERE recent.market = :market AND recent.cutoff_at <= :evaluated_at
              AND recent.observed_at <= :evaluated_at
              AND {live_batch_predicate("recent")}
            ORDER BY recent.observed_at DESC, recent.id DESC LIMIT 1
       ))
     ORDER BY p.id
     LIMIT :cohort_probe_limit
""")

# Same timestamp proof as candidate scoring's point-in-time listing lookup.
_US_LISTING_JOIN = """
    LEFT JOIN public.us_symbol_universe u ON u.symbol = p.symbol AND u.is_active
     AND u.created_at <= b.cutoff_at AND u.updated_at <= b.cutoff_at
     AND u.exchange IN ('NASD', 'NYSE', 'AMEX')
"""


def _statement(market: OutcomeMarket):
    bars = {"kr": _KR_BARS, "kr_nxt": _KR_BARS, "us": _US_BARS, "upbit": _UPBIT_BARS}[
        market
    ]
    is_kr = market in ("kr", "kr_nxt")
    unreconciled = _UNRECONCILED if is_kr else "FALSE"
    official = _OFFICIAL_JOIN if is_kr else ""
    listing_join = _US_LISTING_JOIN if market == "us" else ""
    listing = "u.exchange" if market == "us" else "NULL::text"
    coverage_join = _UPBIT_COVERAGE_JOIN if market == "upbit" else ""
    covered = "coverage.covered_until" if market == "upbit" else "NULL::timestamptz"
    return text(f"""
        WITH plans AS (
            SELECT p.id, b.id AS batch_id, p.market, p.symbol, p.state, p.side,
                   p.reason_code, p.mock_only,
                   p.buy_limit_price, p.sell_target_price, p.stop_price,
                   p.invalidation_price, p.valid_until, b.cutoff_at,
                   p.inputs ->> 'scoring_run_id' AS scoring_run_id,
                   p.inputs ->> 'scoring_board' AS board,
                   CAST(p.inputs ->> 'scoring_rank' AS integer) AS rank,
                   {listing} AS listing_venue,
                   {_WINDOW_START} AS window_start,
                   {covered} AS covered_until,
                   coalesce({unreconciled}, FALSE) AS unreconciled_close,
                   least(p.valid_until, :evaluated_at) - interval '1 minute' AS last_minute
              FROM public.level_plans p
              JOIN public.level_plan_batches b ON b.id = p.batch_id
              {official}
              {listing_join}
              {coverage_join}
             WHERE p.id = ANY(CAST(:plan_ids AS bigint[]))
        )
        SELECT p.*, minute.*
        FROM plans p
        LEFT JOIN LATERAL (
            {bars}
            AND p.state = 'active' AND NOT p.unreconciled_close
        ) minute ON TRUE
        ORDER BY p.id, minute.start
    """)


@dataclass(frozen=True)
class PlanBars:
    """One stored plan with its minutes and how far collection is proven."""

    first: RowMapping
    bars: list[Minute]
    covered_until: datetime | None


async def stream_plan_bars(
    db: AsyncSession,
    market: OutcomeMarket,
    plan_ids: Iterable[int],
    now: datetime,
) -> AsyncIterator[PlanBars]:
    """Stream the given plans' stored minutes at ``now``, one plan at a time.

    The caller owns the (read-only) snapshot. Plans come in plan-id order; a
    plan with no stored minute yields an empty list.
    """
    params = {
        "plan_ids": list(plan_ids),
        "evaluated_at": now,
        "venue": "NTX" if market == "kr_nxt" else "KRX",
        "segments": ["NXT_PRE", "NXT_POST"] if market == "kr_nxt" else ["KRX_REGULAR"],
    }
    records = await db.stream(_statement(market), params)
    try:
        first = None
        bars: list[Minute] = []
        async for record in records.mappings().yield_per(256):
            if first is None or record.id != first.id:
                if first is not None:
                    yield _plan_bars(first, bars, market, now)
                first, bars = record, []
            if record.start is not None:
                bars.append(
                    Minute(
                        record.start,
                        record.received_at,
                        record.low,
                        record.high,
                        record.close,
                        0 if record.volume is None else record.volume,
                    )
                )
        if first is not None:
            yield _plan_bars(first, bars, market, now)
    finally:
        await records.close()


def _plan_bars(
    first: RowMapping, bars: list[Minute], market: OutcomeMarket, now: datetime
) -> PlanBars:
    if market == "upbit" or first.state == "watch":
        covered_until = first.covered_until
    else:
        # KR and US publish no coverage receipt: continuity comes from the rows.
        covered_until = continuous_until(
            market,
            first.window_start,
            min(first.valid_until, now),
            {bar.start for bar in bars},
        )
    return PlanBars(first, bars, covered_until)


def _outcome_row(plan: PlanBars, market: OutcomeMarket, now: datetime) -> OutcomeRow:
    first = plan.first
    levels = (
        None
        if first.state == "watch"
        else Levels(
            first.buy_limit_price,
            first.sell_target_price,
            first.stop_price,
            first.invalidation_price,
            first.valid_until,
        )
    )
    result = evaluate(
        levels,
        plan.bars,
        cutoff_at=first.cutoff_at,
        evaluated_at=now,
        covered_until=plan.covered_until,
        watch_reason=first.reason_code,
        unreconciled_close=first.unreconciled_close,
        buy_plan=first.side in (None, "buy"),
    )
    if (
        market == "us"
        and result.outcome == "no_minute_bars"
        and first.listing_venue is None
    ):
        result.reason = "listing_venue_unproven"
    return OutcomeRow(
        **result.model_dump(),
        plan_id=first.id,
        market=market,
        symbol=first.symbol,
        cutoff_at=first.cutoff_at,
        valid_until=first.valid_until,
        mock_only=first.mock_only,
        scoring_run_id=first.scoring_run_id,
        board=first.board,
        rank=first.rank,
    )


async def evaluate_plan_ids(
    db: AsyncSession,
    market: OutcomeMarket,
    plan_ids: Iterable[int],
    now: datetime,
) -> tuple[list[OutcomeRow], set[int]]:
    """Evaluate the given plans against stored minutes at ``now``.

    The caller owns the (read-only) snapshot. Returns the rows in plan-id order
    and the ids of the batches they came from.
    """
    rows: list[OutcomeRow] = []
    batches: set[int] = set()
    async for plan in stream_plan_bars(db, market, plan_ids, now):
        rows.append(_outcome_row(plan, market, now))
        batches.add(plan.first.batch_id)
    return rows, batches


@dataclass(frozen=True)
class Cohort:
    """Every evaluated plan row of a cohort and the batches they came from."""

    rows: list[OutcomeRow]
    batch_ids: set[int]


async def read_cohort(
    db: AsyncSession,
    market: OutcomeMarket,
    now: datetime,
    *,
    start_date: date | None = None,
    end_date: date | None = None,
    run_id: str | None = None,
    batch_id: int | None = None,
) -> Cohort:
    """The cohort's plan rows. The caller owns the read-only snapshot."""
    plan_ids = (
        await db.scalars(
            _COHORT,
            {
                "market": market,
                "start_date": start_date,
                "end_date": end_date,
                "run_id": run_id,
                "batch_id": batch_id,
                "evaluated_at": now,
                "latest_only": start_date is None
                and end_date is None
                and run_id is None
                and batch_id is None,
                "cohort_probe_limit": MAX_COHORT_PLANS + 1,
            },
        )
    ).all()
    if len(plan_ids) > MAX_COHORT_PLANS:
        raise OutcomeCohortTooLarge(
            "At most 300 plans per report. Narrow the date or run filters."
        )
    if not plan_ids:
        return Cohort([], set())
    rows, batches = await evaluate_plan_ids(db, market, plan_ids, now)
    return Cohort(rows, batches)


def cohort_report(
    cohort: Cohort, now: datetime, *, limit: int, offset: int
) -> OutcomeReport:
    batches = cohort.batch_ids
    rows = cohort.rows
    return OutcomeReport(
        evaluated_at=now,
        batch_id=next(iter(batches)) if len(batches) == 1 else None,
        rows=rows[offset : offset + limit],
        aggregate=aggregate(rows),
        target_first_comparison=compare_target_first(rows),
        total=len(rows),
        next_offset=offset + limit if offset + limit < len(rows) else None,
    )


async def read_outcomes(
    db: AsyncSession,
    market: OutcomeMarket,
    *,
    start_date: date | None = None,
    end_date: date | None = None,
    run_id: UUID | None = None,
    batch_id: int | None = None,
    evaluated_at: datetime | None = None,
    limit: int = DEFAULT_PAGE_SIZE,
    offset: int = 0,
) -> OutcomeReport:
    """Read a bounded cohort in a read-only snapshot with an 8 s statement timeout.

    Pass the ``batch_id`` and ``evaluated_at`` of the first page back to read a
    later page: both are pinned, so a batch or minute stored in between cannot
    change the cohort, its total or its aggregate.
    """
    from app.services.retro_v1.envelope import read_snapshot

    now = evaluated_at if evaluated_at is not None else datetime.now(UTC)
    async with read_snapshot(db):
        cohort = await read_cohort(
            db,
            market,
            now,
            start_date=start_date,
            end_date=end_date,
            run_id=None if run_id is None else str(run_id),
            batch_id=batch_id,
        )
    return cohort_report(cohort, now, limit=limit, offset=offset)
