"""CI-only PostgreSQL round trip for level-plan batches (hk 7464).

The tables are insert-only, so every run uses a fresh far-future symbol so the
version sequence starts at one.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.services.level_plans import outcomes, rules, service, store
from app.services.level_plans.producer import MarketPlans

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def _now() -> datetime:
    """A fresh far-future instant so parallel suites never share a symbol."""
    minutes = int(uuid4().hex[:6], 16) % 500_000
    return datetime(2095, 1, 1, tzinfo=UTC) + timedelta(minutes=minutes * 3, seconds=30)


async def _newest_now(session) -> datetime:
    """An instant strictly newer than every stored batch (the reader picks max)."""
    latest = (
        await session.execute(
            text("SELECT max(observed_at) FROM public.level_plan_batches")
        )
    ).scalar_one()
    if latest is None:
        return _now()
    return max(_now(), latest + timedelta(minutes=1))


def _symbol() -> str:
    return "T" + uuid4().hex[:5].upper()


def _plan(symbol: str, now: datetime) -> rules.Plan:
    bars = tuple(
        rules.Bar(
            time=now - timedelta(days=40 - index),
            open=Decimal("100") + Decimal(index) / Decimal("2"),
            high=Decimal("100.6") + Decimal(index) / Decimal("2"),
            low=Decimal("99.4") + Decimal(index) / Decimal("2"),
            close=Decimal("100") + Decimal(index) / Decimal("2"),
        )
        for index in range(40)
    )
    request = rules.PlanRequest(
        market="kr",
        symbol=symbol,
        bars=bars,
        cutoff=now,
        observed_at=now,
        expires_at=now + timedelta(days=7),
    )
    return rules.build_plan(request)


def _batch(
    symbol: str, *, now: datetime, plan: rules.Plan | None = None
) -> MarketPlans:
    built = plan or _plan(symbol, now)
    return MarketPlans(
        market="kr",
        observed_at=now,
        cutoff_at=now,
        session_date=now.date(),
        rules_version="level-plan-v1",
        params={"top_n": 20},
        watchlist_state="absent",
        warnings=(),
        plans=(built,),
        inputs={symbol: {"bars": {"count": 40}}},
    )


async def test_two_batches_assign_versions_and_the_reader_serves_the_newest(
    db_session,
) -> None:
    symbol = _symbol()
    now = await _newest_now(db_session)
    first = await store.insert_batch(db_session, _batch(symbol, now=now))
    second = await store.insert_batch(db_session, _batch(symbol, now=now))
    await db_session.commit()

    assert second > first
    versions = [
        row.plan_version
        for row in (
            await db_session.execute(
                text(
                    "SELECT plan_version FROM public.level_plans "
                    "WHERE symbol = :symbol ORDER BY plan_version"
                ),
                {"symbol": symbol},
            )
        ).all()
    ]
    assert versions == [1, 2]

    current = await service.read_current(db_session, "kr", symbol=symbol)
    assert current is not None
    (row,) = current["plans"]
    assert row["plan_version"] == 2
    assert row["state"] in {"active", "watch"}
    assert isinstance(row["input_sha256"], str)


async def test_as_of_plan_excludes_writer_transaction_straddling_cutoff(
    db_session,
) -> None:
    symbol = _symbol()
    started_at = await db_session.scalar(text("SELECT transaction_timestamp()"))
    cutoff = await db_session.scalar(text("SELECT clock_timestamp()"))
    assert started_at <= cutoff

    await store.insert_batch(db_session, _batch(symbol, now=started_at))
    await db_session.commit()

    assert await service.read_as_of(db_session, "kr", symbol, cutoff) is None
    later = await db_session.scalar(text("SELECT clock_timestamp()"))
    tracking = await db_session.scalar(text("SHOW track_commit_timestamp"))
    plan = await service.read_as_of(db_session, "kr", symbol, later)
    if tracking == "on":
        assert plan is not None
        assert plan["plan_version"] == 1
    else:
        assert plan is None


async def test_rows_are_served_with_exact_decimal_strings(db_session) -> None:
    symbol = _symbol()
    now = await _newest_now(db_session)
    plan = _plan(symbol, now)
    await store.insert_batch(db_session, _batch(symbol, now=now, plan=plan))
    await db_session.commit()

    current = await service.read_current(db_session, "kr", symbol=symbol)
    (row,) = current["plans"]
    if plan.state == "active":
        assert Decimal(row["buy_limit_price"]) == plan.buy_limit_price
        assert Decimal(row["quantity"]) == plan.quantity
        assert Decimal(row["sell_target_price"]) == plan.sell_target_price
    else:
        assert row["reason_code"] == plan.reason_code


async def test_updates_deletes_and_truncates_are_refused(db_session) -> None:
    symbol = _symbol()
    batch_id = await store.insert_batch(db_session, _batch(symbol, now=_now()))
    await db_session.commit()
    for statement in (
        "UPDATE public.level_plans SET state = 'watch' WHERE batch_id = :b",
        "DELETE FROM public.level_plans WHERE batch_id = :b",
        "UPDATE public.level_plan_batches SET plan_count = 0 WHERE id = :b",
        "DELETE FROM public.level_plan_batches WHERE id = :b",
        "TRUNCATE public.level_plans",
    ):
        with pytest.raises(DBAPIError):
            await db_session.execute(text(statement), {"b": batch_id})
        await db_session.rollback()


async def test_a_reason_outside_the_vocabulary_is_rejected(db_session) -> None:
    symbol = _symbol()
    now = _now()
    plan = _plan(symbol, now)
    broken = replace(
        plan,
        state="watch",
        reason_code="not_a_reason",
        rationale_codes=("not_a_reason",),
        buy_limit_price=None,
        buy_max_price=None,
        quantity=None,
        notional=None,
        sell_target_price=None,
        stop_price=None,
        invalidation_price=None,
        valid_until=None,
    )
    with pytest.raises(IntegrityError):
        await store.insert_batch(db_session, _batch(symbol, now=now, plan=broken))
    await db_session.rollback()


async def test_an_active_row_without_prices_is_rejected(db_session) -> None:
    symbol = _symbol()
    now = _now()
    plan = _plan(symbol, now)
    broken = replace(plan, state="active", reason_code=None, buy_limit_price=None)
    with pytest.raises(IntegrityError):
        await store.insert_batch(db_session, _batch(symbol, now=now, plan=broken))
    await db_session.rollback()


async def test_derived_plan_is_read_by_the_scoring_run_id(db_session) -> None:
    """hk 7906: the plan inputs carry the run the read API joins on."""
    symbol = _symbol()
    other = _symbol()
    run_id = str(uuid4())
    now = await _newest_now(db_session)
    linked = replace(
        _batch(symbol, now=now),
        inputs={
            symbol: {
                "scoring_run_id": run_id,
                "scoring_board": "buy",
                "scoring_rank": 1,
                "scoring_score": "1/2",
            }
        },
    )
    await store.insert_batch(db_session, linked)
    await store.insert_batch(db_session, _batch(other, now=now))
    await db_session.commit()

    found = await service.read_derived_for_run(
        db_session, "kr", run_id, [symbol, other]
    )
    assert set(found) == {symbol}
    plan = found[symbol]
    assert plan["scoring_run_id"] == run_id
    assert plan["derived_after_cutoff"] is True
    assert plan["market"] == "kr"
    assert plan["rules_version"] == "level-plan-v1"

    missing_run = str(uuid4())
    assert (
        await service.read_derived_for_run(db_session, "kr", missing_run, [symbol])
        == {}
    )
    assert await service.read_derived_for_run(db_session, "kr", run_id, []) == {}


async def test_outcome_snapshot_uses_venue_receipts_and_reference_session(db_session):
    from tests.services.retro_v1.test_session_observation_db import _create_table_sql

    for migration, table in (
        ("20260803_research_kr_candles.py", "research.kr_candles_1m"),
        (
            "20261126_hk6757_kr_auction_revisions.py",
            "research.kr_auction_minute_revisions",
        ),
    ):
        if (
            await db_session.scalar(text("SELECT to_regclass(:name)"), {"name": table})
            is None
        ):
            await db_session.execute(text(_create_table_sql(migration, table)))

    cutoff = _now().replace(hour=0, minute=0, second=0)
    minute = timedelta(minutes=1)
    evaluation = cutoff + 5 * minute
    reference = cutoff - timedelta(days=1)
    run = uuid4()
    symbol, excluded = _symbol(), _symbol()

    for name in (symbol, excluded):
        plan = replace(
            _plan(name, cutoff),
            state="active",
            reason_code=None,
            buy_limit_price=Decimal(100),
            buy_max_price=Decimal(101),
            sell_target_price=Decimal(110),
            stop_price=Decimal(90),
            invalidation_price=Decimal(92),
            quantity=Decimal(1),
            notional=Decimal(100),
            valid_until=cutoff + timedelta(days=7),
        )
        inputs = {
            "bars": {"last_at": reference.isoformat(), "last_close": "101"},
            "scoring_run_id": str(run),
            "scoring_board": "buy",
            "scoring_rank": 2,
        }
        batch = replace(_batch(name, now=cutoff, plan=plan), inputs={name: inputs})
        await store.insert_batch(db_session, batch)

    await db_session.execute(
        text("""
            INSERT INTO public.krx_official_daily
                (symbol, session_date, market, close_price, source, first_received_at)
            VALUES (:symbol, :day, 'kospi', 100, 'KRX', :seen)
        """),
        {"symbol": excluded, "day": reference.date(), "seen": cutoff},
    )
    await db_session.execute(
        text("""
            INSERT INTO research.kr_candles_1m
                (time_utc, session_date_kst, symbol, venue, session_segment, source,
                 open, high, low, close, volume, value, retrieved_at, batch_id)
            VALUES (:start, :day, :symbol, :venue, :segment, 'KIS',
                    101, :high, :low, 101, :volume, 101, :received, 'hk7963-test')
        """),
        [
            {
                "start": cutoff + index * minute,
                "day": cutoff.date(),
                "symbol": symbol,
                "venue": venue,
                "segment": segment,
                "high": high,
                "low": low,
                "volume": volume,
                "received": received,
            }
            for index, venue, segment, low, high, volume, received in [
                (0, "KRX", "KRX_REGULAR", 99, 106, 1, cutoff + minute),
                (1, "NTX", "NXT_OVERLAP", 85, 120, 1, cutoff + 2 * minute),
                (1, "KRX", "KRX_REGULAR", 85, 120, 0, cutoff + 2 * minute),
                (2, "KRX", "KRX_REGULAR", 85, 120, 1, evaluation + 2 * minute),
                (3, "KRX", "KRX_REGULAR", 99, 109, 1, cutoff + 4 * minute),
                (4, "KRX", "UNKNOWN", 85, 120, 1, evaluation),
            ]
        ],
    )
    await db_session.execute(
        text("""
            INSERT INTO research.kr_auction_minute_revisions
                (time_utc, symbol, venue, open, high, low, close, volume, revised_at)
            VALUES (:start, :symbol, 'KRX', 101, 110, 99, 101, 1, :revised)
        """),
        {
            "start": cutoff + 3 * minute,
            "symbol": symbol,
            "revised": evaluation + minute,
        },
    )
    await db_session.commit()

    report = await outcomes.read_outcomes(
        db_session,
        "kr",
        run_id=run,
        start_date=cutoff.date(),
        end_date=cutoff.date(),
        evaluated_at=evaluation,
    )
    by_symbol = {row.symbol: row for row in report.rows}
    assert by_symbol[symbol].outcome == "pending"
    assert by_symbol[symbol].touched_at == cutoff
    assert by_symbol[excluded].outcome == "excluded_unreconciled_close"
    assert report.aggregate[0].touch_rate == 1

    changed = await outcomes.read_outcomes(
        db_session,
        "kr",
        run_id=run,
        evaluated_at=evaluation + minute,
    )
    updated = next(row for row in changed.rows if row.symbol == symbol)
    assert updated.outcome == "target_hit"
    assert updated.exit_at == cutoff + 3 * minute


async def test_us_outcomes_do_not_use_listing_updated_after_plan_cutoff(db_session):
    from app.models.us_symbol_universe import USSymbolUniverse
    from tests.services.retro_v1.test_session_observation_db import _create_table_sql

    market = "us"
    table = "research.us_candles_1m"
    if (
        await db_session.scalar(text("SELECT to_regclass(:name)"), {"name": table})
        is None
    ):
        await db_session.execute(
            text(_create_table_sql("20261124_hk6145_session_minutes.py", table))
        )
    cutoff = _now().replace(hour=15, minute=0, second=0)
    interval = timedelta(minutes=1)
    evaluation = cutoff + 5 * interval
    symbol = _symbol()
    run = uuid4()
    plan = replace(
        _plan(symbol, cutoff),
        market=market,
        quote_currency="USD",
        state="active",
        reason_code=None,
        buy_limit_price=Decimal(100),
        buy_max_price=Decimal(101),
        sell_target_price=Decimal(110),
        stop_price=Decimal(90),
        invalidation_price=Decimal(92),
        quantity=Decimal(1),
        notional=Decimal(100),
        valid_until=cutoff + timedelta(days=7),
    )
    await store.insert_batch(
        db_session,
        replace(
            _batch(symbol, now=cutoff, plan=plan),
            market=market,
            inputs={symbol: {"scoring_run_id": str(run)}},
        ),
    )
    universe = USSymbolUniverse(
        symbol=symbol,
        exchange="NASD",
        is_active=True,
        created_at=cutoff - interval,
        updated_at=cutoff - interval,
    )
    db_session.add(universe)
    await db_session.execute(
        text("""
        INSERT INTO research.us_candles_1m (
            time_utc, session_date, symbol, venue, session_segment, source,
            open, high, low, close, volume, value, retrieved_at, batch_id
        ) VALUES
            (:start, :day, :symbol, 'NASD', 'US_REGULAR', 'KIS', 101, 102, 99, 101,
             1, 101, :seen, 'hk7963-us-test'),
            (:start, :day, :symbol, 'NYSE', 'US_REGULAR', 'KIS', 101, 102, 99, 101,
             1, 101, :seen, 'hk7963-us-test')
    """),
        {
            "start": cutoff,
            "day": cutoff.date(),
            "symbol": symbol,
            "seen": cutoff + interval,
        },
    )
    await db_session.commit()

    proven = await outcomes.read_outcomes(
        db_session, "us", run_id=run, evaluated_at=evaluation
    )
    assert proven.rows[0].touched_at == cutoff

    await db_session.execute(
        text(
            "UPDATE public.us_symbol_universe SET exchange = 'NYSE', updated_at = :seen WHERE symbol = :symbol"
        ),
        {"seen": cutoff + interval, "symbol": symbol},
    )
    await db_session.commit()
    after_transfer = await outcomes.read_outcomes(
        db_session, "us", run_id=run, evaluated_at=evaluation
    )
    row = after_transfer.rows[0]
    assert (row.outcome, row.reason, row.touched_at) == (
        "no_minute_bars",
        "listing_venue_unproven",
        None,
    )
