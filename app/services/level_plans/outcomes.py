"""Read-only retrospective evaluation of level plans against observed minutes."""

from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from itertools import chain, groupby
from typing import Annotated, Literal, get_args
from uuid import UUID

from pydantic import BaseModel, PlainSerializer, WithJsonSchema
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

OutcomeMarket = Literal["kr", "kr_nxt", "us", "upbit"]
Outcome = Literal[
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
_ONE_MINUTE = timedelta(minutes=1)
_UNOBSERVABLE = {"not_evaluated", "excluded_unreconciled_close", "no_minute_bars"}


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


class OutcomeReport(BaseModel):
    evaluated_at: datetime
    rows: list[OutcomeRow]
    aggregate: list[OutcomeGroup]


def evaluate(
    levels: Levels | None,
    bars: Iterable[Minute],
    *,
    cutoff_at: datetime,
    evaluated_at: datetime,
    watch_reason: str | None = None,
    unreconciled_close: bool = False,
) -> Result:
    """Apply the first-event rules to minutes in chronological order."""
    if levels is None:
        return Result(outcome="not_evaluated", reason=watch_reason)
    if unreconciled_close:
        return Result(outcome="excluded_unreconciled_close")
    end = min(levels.valid_until, evaluated_at)
    touched_at = None
    last_close = None
    highest = lowest = None
    has_bars = False
    outcome: Outcome = "pending"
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
        if touched_at is None:
            if bar.low <= levels.entry:
                touched_at = bar.start
                if closed_at < levels.valid_until:
                    last_close = bar.close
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
    if outcome == "pending" and evaluated_at >= levels.valid_until:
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
    return Result(
        outcome=outcome,
        touched_at=touched_at,
        exit_at=exit_at,
        touch_label=None if touched_at is None else "touch, not a fill",
        entry_reference=None if touched_at is None else levels.entry,
        exit_reference=exit_reference,
        gross_return=gross,
        net_return_10bp=None if gross is None else gross - Decimal("0.001"),
        net_return_25bp=None if gross is None else gross - Decimal("0.0025"),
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
        evaluated = sum(row.outcome not in _UNOBSERVABLE for row in members)
        touched = sum(row.touched_at is not None for row in members)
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
                mean_net_return_10bp=_mean(row.net_return_10bp for row in members),
                mean_net_return_25bp=_mean(row.net_return_25bp for row in members),
                mean_mfe_pct=_mean(row.mfe_pct for row in members),
                mean_mae_pct=_mean(row.mae_pct for row in members),
            )
        )
    return groups


_KR_BARS = """
    SELECT c.time_utc AS start, c.retrieved_at AS received_at,
           coalesce(r.low, c.low) AS low, coalesce(r.high, c.high) AS high,
           coalesce(r.close, c.close) AS close, coalesce(r.volume, c.volume) AS volume
    FROM research.kr_candles_1m c
    LEFT JOIN research.kr_auction_minute_revisions r
      ON (r.symbol, r.venue, r.time_utc) = (c.symbol, c.venue, c.time_utc)
     AND r.revised_at <= :evaluated_at
    WHERE c.symbol = p.symbol AND c.venue = :venue
      AND c.time_utc >= p.cutoff_at AND c.time_utc <= p.last_minute
      AND c.retrieved_at <= :evaluated_at AND coalesce(r.volume, c.volume) > 0
      AND c.batch_id NOT ILIKE '%backfill%' AND c.batch_id NOT ILIKE 'promote-%'
"""
_US_BARS = """
    SELECT c.time_utc AS start, c.retrieved_at AS received_at,
           c.low, c.high, c.close, c.volume
    FROM public.us_symbol_universe u
    JOIN research.us_candles_1m c ON c.symbol = u.symbol AND c.venue = u.exchange
    WHERE u.symbol = p.symbol AND c.time_utc >= p.cutoff_at
      AND c.time_utc <= p.last_minute AND c.retrieved_at <= :evaluated_at AND c.volume > 0
      AND c.batch_id NOT ILIKE '%backfill%' AND c.batch_id NOT ILIKE 'promote-%'
"""
_UPBIT_BARS = """
    SELECT c.time AS start, c.ingested_at AS received_at,
           c.low, c.high, c.close, c.base_volume AS volume
    FROM public.crypto_instruments i
    JOIN public.crypto_candles_1m c ON c.instrument_id = i.id
    WHERE i.venue = 'upbit' AND i.product = 'spot' AND i.venue_symbol = p.symbol
      AND c.time >= p.cutoff_at AND c.time <= p.last_minute
      AND c.ingested_at <= :evaluated_at AND c.is_closed AND c.base_volume > 0
"""
_OFFICIAL_JOIN = """
    LEFT JOIN public.krx_official_daily o ON o.symbol = p.symbol
     AND o.session_date = (CAST(p.inputs #>> '{bars,last_at}' AS timestamptz)
                           AT TIME ZONE 'Asia/Seoul')::date
     AND o.first_received_at <= :evaluated_at
"""
_UNRECONCILED = "o.close_price <> CAST(p.inputs #>> '{bars,last_close}' AS numeric)"


def _statement(market: OutcomeMarket):
    bars = {"kr": _KR_BARS, "kr_nxt": _KR_BARS, "us": _US_BARS, "upbit": _UPBIT_BARS}[
        market
    ]
    is_kr = market in ("kr", "kr_nxt")
    unreconciled = _UNRECONCILED if is_kr else "FALSE"
    official = _OFFICIAL_JOIN if is_kr else ""
    return text(f"""
        WITH plans AS (
            SELECT p.id, p.market, p.symbol, p.state, p.reason_code, p.mock_only,
                   p.buy_limit_price, p.sell_target_price, p.stop_price,
                   p.invalidation_price, p.valid_until, b.cutoff_at,
                   p.inputs ->> 'scoring_run_id' AS scoring_run_id,
                   p.inputs ->> 'scoring_board' AS board,
                   CAST(p.inputs ->> 'scoring_rank' AS integer) AS rank,
                   coalesce({unreconciled}, FALSE) AS unreconciled_close,
                   least(p.valid_until, :evaluated_at) - interval '1 minute' AS last_minute
              FROM public.level_plans p
              JOIN public.level_plan_batches b ON b.id = p.batch_id
              {official}
             WHERE p.market = :market AND b.cutoff_at <= :evaluated_at
               AND b.observed_at <= :evaluated_at AND p.created_at <= :evaluated_at
               AND (CAST(:start_date AS date) IS NULL OR b.session_date >= :start_date)
               AND (CAST(:end_date AS date) IS NULL OR b.session_date <= :end_date)
               AND (CAST(:run_id AS text) IS NULL OR p.inputs ->> 'scoring_run_id' = :run_id)
        )
        SELECT p.*, minute.*
        FROM plans p
        LEFT JOIN LATERAL (
            {bars}
            AND p.state = 'active' AND NOT p.unreconciled_close
        ) minute ON TRUE
        ORDER BY p.id, minute.start
    """)


async def read_outcomes(
    db: AsyncSession,
    market: OutcomeMarket,
    *,
    start_date: date | None = None,
    end_date: date | None = None,
    run_id: UUID | None = None,
    evaluated_at: datetime | None = None,
) -> OutcomeReport:
    """Read the entire cohort in a read-only snapshot with an 8 s statement timeout."""
    from app.services.retro_v1.envelope import read_snapshot

    now = evaluated_at if evaluated_at is not None else datetime.now(UTC)
    params = {
        "market": market,
        "start_date": start_date,
        "end_date": end_date,
        "run_id": str(run_id) if run_id else None,
        "evaluated_at": now,
        "venue": "NTX" if market == "kr_nxt" else "KRX",
    }
    rows = []
    async with read_snapshot(db):
        records = (await db.execute(_statement(market), params)).mappings()
        for _, records_for_plan in groupby(records, key=lambda record: record["id"]):
            first = next(records_for_plan)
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
                (
                    Minute(r.start, r.received_at, r.low, r.high, r.close, r.volume)
                    for r in chain((first,), records_for_plan)
                    if r.start is not None
                ),
                cutoff_at=first.cutoff_at,
                evaluated_at=now,
                watch_reason=first.reason_code,
                unreconciled_close=first.unreconciled_close,
            )
            rows.append(
                OutcomeRow(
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
            )
    return OutcomeReport(evaluated_at=now, rows=rows, aggregate=aggregate(rows))
