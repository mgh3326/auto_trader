"""CI-only PostgreSQL round trip for level-plan batches (hk 7464).

The tables are insert-only, so every run uses a fresh far-future symbol so the
version sequence starts at one.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from datetime import date as _date
from decimal import Decimal
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.services.level_plans import continuity, outcomes, rules, service, store
from app.services.level_plans.producer import MarketPlans
from tests._research_public import adrop_relation, amove_to_public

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


@pytest.fixture
def open_calendar(monkeypatch):
    """Far-future test dates are outside the exchange calendars: call every day open."""
    zone = ZoneInfo("America/New_York")
    monkeypatch.setattr(
        continuity, "trading_session_status", lambda market, day: "open"
    )
    monkeypatch.setattr(
        continuity,
        "regular_session_bounds",
        lambda market, day: (
            datetime.combine(day, time(9, 30), zone).astimezone(UTC),
            datetime.combine(day, time(16, 0), zone).astimezone(UTC),
        ),
    )
    continuity._expected_windows.cache_clear()
    yield
    continuity._expected_windows.cache_clear()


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


async def test_two_batches_of_the_same_plan_keep_one_version_and_a_change_advances_it(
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
    # hk 8003: the second batch restates the same plan, so the version is kept
    assert versions == [1, 1]

    current = await service.read_current(db_session, "kr", symbol=symbol)
    assert current is not None
    (row,) = current["plans"]
    assert row["plan_version"] == 1
    assert row["state"] in {"active", "watch"}
    assert isinstance(row["input_sha256"], str)


async def test_a_changed_execution_advances_the_version_in_the_database(
    db_session,
) -> None:
    symbol = _symbol()
    now = await _newest_now(db_session)
    plan = _plan(symbol, now)
    await store.insert_batch(db_session, _batch(symbol, now=now, plan=plan))
    changed = replace(plan, quantity=(plan.quantity or Decimal("1")) + 1)
    await store.insert_batch(
        db_session, _batch(symbol, now=now + timedelta(minutes=1), plan=changed)
    )
    await db_session.commit()
    versions = (
        (
            await db_session.execute(
                text(
                    "SELECT plan_version FROM public.level_plans "
                    "WHERE symbol = :symbol ORDER BY id"
                ),
                {"symbol": symbol},
            )
        )
        .scalars()
        .all()
    )
    assert list(versions) == [1, 2]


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


async def test_a_newer_mock_account_batch_does_not_become_the_current_batch(
    db_session,
) -> None:
    """hk 8051: market-level live reads keep returning the newest live batch."""
    symbol = _symbol()
    now = await _newest_now(db_session)
    live_id = await store.insert_batch(db_session, _batch(symbol, now=now))
    mock = replace(
        _batch(symbol, now=now + timedelta(minutes=5)),
        params={"top_n": 20, "account": "kis_mock"},
    )
    mock_id = await store.insert_batch(db_session, mock)
    await db_session.commit()

    assert mock_id > live_id
    current = await service.read_current(db_session, "kr", symbol=symbol)
    assert current is not None
    assert current["params"] == {"top_n": 20}  # the live batch, not the mock one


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
    assert [plan["symbol"] for plan in found] == [symbol]
    plan = found[0]
    assert plan["scoring_run_id"] == run_id
    assert plan["derived_after_cutoff"] is True
    assert plan["market"] == "kr"
    assert plan["rules_version"] == "level-plan-v1"
    # hk 8541: the v2 fields say which board row the plan is for, and the plan
    # row it came from.
    assert plan["side"] == "buy"
    assert plan["horizon"] == "short"
    assert plan["row_kind"] is None
    assert isinstance(plan["plan_id"], int) and isinstance(plan["batch_id"], int)
    assert plan["held"] is None

    missing_run = str(uuid4())
    assert (
        await service.read_derived_for_run(db_session, "kr", missing_run, [symbol])
        == []
    )
    assert await service.read_derived_for_run(db_session, "kr", run_id, []) == []


async def test_outcome_snapshot_uses_venue_receipts_and_reference_session(
    db_session, open_calendar
):
    from tests.services.retro_v1.test_session_observation_db import _create_table_sql

    for migration, table in (
        ("20260803_research_kr_candles.py", "research.kr_candles_1m"),
        (
            "20261126_hk6757_kr_auction_revisions.py",
            "research.kr_auction_minute_revisions",
        ),
    ):
        present = table.replace("research.kr_auction", "public.kr_auction")
        if (
            await db_session.scalar(
                text("SELECT to_regclass(:name)"), {"name": present}
            )
            is None
        ):
            await adrop_relation(await db_session.connection(), table)
            await db_session.execute(text(_create_table_sql(migration, table)))
            if present != table:
                await amove_to_public(
                    await db_session.connection(), table.split(".")[1]
                )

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
            INSERT INTO public.kr_candles_1m
                (time, session_date_kst, symbol, venue, session_segment, source,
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
                # Another venue's minute and a zero-volume minute: neither is a bar.
                (1, "NTX", "NXT_OVERLAP", 85, 120, 1, cutoff + 2 * minute),
                (1, "KRX", "KRX_REGULAR", 85, 120, 0, cutoff + 2 * minute),
                # Received after the first two evaluations: until then minute 2 is
                # a collection gap, so nothing behind it is a first event.
                (2, "KRX", "KRX_REGULAR", 101, 102, 1, evaluation + 2 * minute),
                (3, "KRX", "KRX_REGULAR", 99, 109, 1, cutoff + 4 * minute),
                (4, "KRX", "KRX_REGULAR", 101, 102, 1, cutoff + 5 * minute),
                (5, "KRX", "KRX_REGULAR", 101, 102, 1, cutoff + 6 * minute),
                (6, "KRX", "KRX_REGULAR", 101, 102, 1, cutoff + 7 * minute),
                (7, "KRX", "UNKNOWN", 85, 120, 1, evaluation),
            ]
        ],
    )
    await db_session.execute(
        text("""
            INSERT INTO public.kr_auction_minute_revisions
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
    assert by_symbol[symbol].reason == "collection_gap"
    assert by_symbol[symbol].touched_at == cutoff
    assert by_symbol[excluded].outcome == "excluded_unreconciled_close"
    assert report.aggregate[0].counts == {
        "pending": 1,
        "excluded_unreconciled_close": 1,
    }
    assert report.aggregate[0].touch_rate is None

    # The revision is visible now, but minute 2 is still missing: the target at
    # minute 3 is not provably the first event.
    gap = await outcomes.read_outcomes(
        db_session,
        "kr",
        run_id=run,
        evaluated_at=evaluation + minute,
    )
    held = next(row for row in gap.rows if row.symbol == symbol)
    assert (held.outcome, held.reason) == ("pending", "collection_gap")
    assert held.exit_at is None

    changed = await outcomes.read_outcomes(
        db_session,
        "kr",
        run_id=run,
        evaluated_at=evaluation + 2 * minute,
    )
    updated = next(row for row in changed.rows if row.symbol == symbol)
    assert (updated.outcome, updated.reason) == ("target_hit", None)
    assert updated.exit_at == cutoff + 3 * minute


async def test_us_outcomes_do_not_use_listing_updated_after_plan_cutoff(
    db_session, open_calendar
):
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
        INSERT INTO public.us_candles_1m (
            time, session_date, symbol, exchange, session_segment, source,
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


# --- hk 8002: v2 plumbing ------------------------------------------------------

_RAW_PLAN = """
    INSERT INTO public.level_plans
      (batch_id, market, symbol, plan_version, state, reason_code,
       rationale_codes, quote_currency, budget, budget_source, data_cutoff,
       mock_only, input_sha256, inputs, {extra_columns})
    VALUES
      (:batch_id, 'kr', :symbol, 1, :state, :reason_code,
       ARRAY['swing_support'], 'KRW', 1000, 'default', :cutoff,
       :mock_only, :sha, CAST(:inputs AS jsonb), {extra_values})
"""
_ACTIVE_NUMBERS = {
    "buy_limit_price": 100,
    "buy_max_price": 101,
    "quantity": 1,
    "notional": 100,
    "sell_target_price": 110,
    "stop_price": 90,
    "invalidation_price": 88,
    "valid_until": None,  # replaced with cutoff + 1 day
}


async def _raw_plan(
    db_session, symbol: str, *, state: str = "watch", **columns
) -> None:
    """Insert one row with explicit columns (the writer is bypassed on purpose)."""
    now = await _newest_now(db_session)
    batch_id = await store.insert_batch(
        db_session, replace(_batch(symbol, now=now), plans=())
    )
    run = columns.pop("inputs_run", None)
    values: dict = {
        "batch_id": batch_id,
        "symbol": symbol,
        "state": state,
        "reason_code": None if state == "active" else "zone_empty",
        "cutoff": now,
        "mock_only": columns.pop("mock_only", True),
        "sha": "0" * 64,
        "inputs": json.dumps({} if run is None else {"scoring_run_id": run}),
    }
    names = list(columns)
    if state == "active":
        values.update(_ACTIVE_NUMBERS, valid_until=now + timedelta(days=1))
        # a caller may null a number the row must not carry (a reduce row's buy zone)
        names += [name for name in _ACTIVE_NUMBERS if name not in columns]
    values.update(columns)
    # A JSON column gets an explicit cast, as the writer does.
    placeholders = [
        f"CAST(:{name} AS jsonb)" if name == "trigger_params" else f":{name}"
        for name in names
    ]
    statement = _RAW_PLAN.format(
        extra_columns=", ".join(names) or "side",
        extra_values=", ".join(placeholders) or "NULL",
    )
    await db_session.execute(text(statement), values)


_V2_GROUP = {
    "session": "krx_regular",
    "venue": "KRX",
    "account_type": "mock",
    "side": "buy",
    "rule_version": "level-plan-v1",
    "horizon": "short",
}
_V2_ORDER = {
    "trigger_kind": "price_at_or_below",
    "trigger_params": '{"price": "100"}',
    "price_method": "limit_zone",
    "price_lower": 100,
    "price_upper": 101,
}


async def test_the_writer_stores_the_v2_fields_and_the_join_keys(db_session) -> None:
    symbol = _symbol()
    run_id = str(uuid4())
    now = await _newest_now(db_session)
    plan = replace(_plan(symbol, now), mock_only=True)
    batch = replace(
        _batch(symbol, now=now, plan=plan),
        params={"top_n": 20, "scoring_run_id": run_id},
    )
    batch_id = await store.insert_batch(db_session, batch)
    await db_session.commit()

    stored = (
        await db_session.execute(
            text(
                "SELECT id, batch_id, plan_version, CAST(scoring_run_id AS text) AS run, "
                "session, venue, account_type, side, rule_version, horizon, "
                "trigger_kind, trigger_params, price_method, price_lower, "
                "price_upper, judgement, thesis_state, next_review_date, state "
                "FROM public.level_plans WHERE symbol = :symbol"
            ),
            {"symbol": symbol},
        )
    ).one()
    assert stored.batch_id == batch_id
    assert stored.plan_version == 1
    assert stored.run == run_id
    assert (stored.session, stored.venue, stored.side) == ("krx_regular", "KRX", "buy")
    assert (stored.account_type, stored.horizon) == ("mock", "short")
    # hk 8003: the row names the v2 rule; the batch keeps level-plan-v1.
    assert stored.rule_version == "level-plan-v2-rule-1"
    assert (stored.judgement, stored.thesis_state, stored.next_review_date) == (
        None,
        None,
        None,
    )
    if stored.state == "active":
        assert stored.trigger_kind == "ask_at_or_below"
        assert Decimal(stored.trigger_params["price"]) == plan.buy_limit_price
        assert stored.trigger_params["session"] == "krx_regular"
        assert stored.trigger_params["venue"] == "KRX"
        assert stored.trigger_params["max_quote_age_seconds"] == "5"
        assert stored.price_method == "limit_at_plan"
        assert stored.price_lower == plan.buy_limit_price
        assert stored.price_upper == plan.buy_max_price
    else:
        assert stored.trigger_kind is None
        assert stored.price_method is None

    current = await service.read_current_v2(db_session, "kr", symbol=symbol)
    assert current["batch_id"] == batch_id
    assert current["scoring_run_id"] == run_id
    (row,) = current["plans"]
    assert row["v2_source"] == "stored"
    assert row["plan_id"] == stored.id
    assert row["batch_id"] == batch_id
    assert row["plan_version"] == 1
    assert row["scoring_run_id"] == run_id
    # v1 still serves the same row with its v1 keys only.
    v1 = await service.read_current(db_session, "kr", symbol=symbol)
    assert "session" not in v1["plans"][0]
    assert "scoring_run_id" not in v1["plans"][0]


async def test_a_batch_without_a_scoring_run_stores_a_null_run(db_session) -> None:
    symbol = _symbol()
    await store.insert_batch(
        db_session, _batch(symbol, now=await _newest_now(db_session))
    )
    await db_session.commit()
    run = await db_session.scalar(
        text("SELECT scoring_run_id FROM public.level_plans WHERE symbol = :s"),
        {"s": symbol},
    )
    assert run is None


async def test_a_scoring_run_that_is_not_a_uuid_is_refused_before_any_write(
    db_session,
) -> None:
    symbol = _symbol()
    batch = replace(
        _batch(symbol, now=_now()), params={"top_n": 20, "scoring_run_id": "not-a-uuid"}
    )
    with pytest.raises(ValueError):
        await store.insert_batch(db_session, batch)
    await db_session.rollback()


async def test_a_row_stored_before_v2_is_derived_and_finds_its_run_in_the_inputs(
    db_session,
) -> None:
    symbol = _symbol()
    run_id = str(uuid4())
    await _raw_plan(db_session, symbol, state="active", inputs_run=run_id)
    await db_session.commit()

    current = await service.read_current_v2(db_session, "kr", symbol=symbol)
    (row,) = current["plans"]
    assert row["v2_source"] == "derived"
    assert row["scoring_run_id"] == run_id
    assert row["side"] == "buy"
    assert row["horizon"] == "short"
    assert row["trigger"] == {"kind": "price_at_or_below", "params": {"price": "100"}}
    assert row["order_price"]["lower_bound"] == "100"
    assert row["order_price"]["upper_bound"] == "101"


@pytest.mark.parametrize(
    "columns",
    [
        # a partial group
        {"side": "buy"},
        # an unknown market/venue/session combination
        {**_V2_GROUP, "venue": "NXT"},
        # live account on a mock-only plan
        {**_V2_GROUP, "account_type": "live"},
        # an unknown word
        {**_V2_GROUP, "horizon": "medium"},
        # a long horizon needs the thesis and the review date
        {**_V2_GROUP, "horizon": "long"},
        # a short horizon carries no judgement
        {**_V2_GROUP, "judgement": "hold"},
        # a watch row has no trigger
        {**_V2_GROUP, **_V2_ORDER},
    ],
)
async def test_a_v2_row_that_breaks_a_rule_is_refused(db_session, columns) -> None:
    with pytest.raises(IntegrityError):
        await _raw_plan(db_session, _symbol(), state="watch", **columns)
    await db_session.rollback()


async def test_an_active_v2_row_needs_its_trigger_and_order_price(db_session) -> None:
    with pytest.raises(IntegrityError):
        await _raw_plan(db_session, _symbol(), state="active", **_V2_GROUP)
    await db_session.rollback()
    await _raw_plan(db_session, _symbol(), state="active", **_V2_GROUP, **_V2_ORDER)
    await db_session.rollback()


async def test_a_reduce_long_horizon_row_is_accepted(db_session) -> None:
    await _raw_plan(
        db_session,
        _symbol(),
        state="active",
        **{**_V2_GROUP, "side": "reduce", "horizon": "long"},
        **{**_V2_ORDER, "trigger_kind": "price_at_or_above"},
        judgement="reduce",
        thesis_state="weakened",
        next_review_date=_date(2095, 1, 8),
        buy_limit_price=None,
        buy_max_price=None,
    )
    await db_session.rollback()


# --- hk 8024: reduce rows carry no buy zone ------------------------------------

_REDUCE = {**_V2_GROUP, "side": "reduce"}
_NO_BUY_ZONE = {"buy_limit_price": None, "buy_max_price": None}


async def test_an_active_reduce_row_needs_no_buy_zone_and_may_not_carry_one(
    db_session,
) -> None:
    await _raw_plan(
        db_session, _symbol(), state="active", **_REDUCE, **_V2_ORDER, **_NO_BUY_ZONE
    )
    await db_session.rollback()
    # a reduce row never carries a buy zone (v2_reduce_buy_zone)
    with pytest.raises(IntegrityError):
        await _raw_plan(db_session, _symbol(), state="active", **_REDUCE, **_V2_ORDER)
    await db_session.rollback()


async def test_a_buy_row_and_a_pre_v2_row_still_need_their_buy_zone(db_session) -> None:
    with pytest.raises(IntegrityError):
        await _raw_plan(
            db_session,
            _symbol(),
            state="active",
            **_V2_GROUP,
            **_V2_ORDER,
            **_NO_BUY_ZONE,
        )
    await db_session.rollback()
    # a row stored before v2 has side NULL: the relaxed CHECK must not pass it
    with pytest.raises(IntegrityError):
        await _raw_plan(db_session, _symbol(), state="active", **_NO_BUY_ZONE)
    await db_session.rollback()


async def test_a_held_symbols_reduce_row_round_trips_and_keeps_its_version(
    db_session,
) -> None:
    from app.services.level_plans import held
    from tests.services.level_plans.test_held import _peak_bars

    symbol = _symbol()
    now = await _newest_now(db_session)
    context = held.HeldContext(
        held_quantity=Decimal(120),
        account_quantities=(("kis:aaaaaaaaaaaaaaaa", Decimal(120)),),
        reserved_quantity=Decimal(20),
        session_date=now.date(),
    )

    def build(at: datetime) -> MarketPlans:
        result = held.plan_held(
            rules.PlanRequest(
                market="kr",
                symbol=symbol,
                bars=_peak_bars(at),
                cutoff=at,
                observed_at=at,
                expires_at=now + timedelta(days=6),
            ),
            context,
        )
        assert result.plan.state == "active"
        return replace(
            _batch(symbol, now=at, plan=result.plan),
            inputs={symbol: {"held": result.record, "scoring_board": "sell"}},
        )

    first = await store.insert_batch(db_session, build(now))
    second = await store.insert_batch(db_session, build(now + timedelta(minutes=30)))
    await db_session.commit()

    versions = (
        (
            await db_session.execute(
                text(
                    "SELECT plan_version, side, buy_limit_price, trigger_kind, "
                    "price_method, quantity FROM public.level_plans "
                    "WHERE symbol = :s ORDER BY id"
                ),
                {"s": symbol},
            )
        )
        .mappings()
        .all()
    )
    assert second > first
    # the restated plan keeps its version: only explanation moved
    assert [row["plan_version"] for row in versions] == [1, 1]
    assert {row["side"] for row in versions} == {"reduce"}
    assert versions[0]["buy_limit_price"] is None
    assert versions[0]["trigger_kind"] == "bid_target_or_stop"
    assert versions[0]["price_method"] == "limit_at_bid"
    assert versions[0]["quantity"] == Decimal(100)

    current = await service.read_current_v2(db_session, "kr", symbol=symbol)
    (row,) = current["plans"]
    assert row["side"] == "reduce" and row["held"]["decision"] == "reduce"
    assert row["held"]["quantity"]["planned"] == "100"
    assert row["order_price"]["params"]["max_slippage_bps"] == "100"
    # every batch v1 read (a buy-zone shape with no side) leaves the reduce row out
    legacy = await service.read_current(db_session, "kr", symbol=symbol)
    assert legacy["plans"] == []
    run = str(uuid4())
    assert await service.read_derived_for_run(db_session, "kr", run, [symbol]) == []
    assert (
        await service.read_as_of(db_session, "kr", symbol, now + timedelta(days=1))
        is None
    )


async def test_the_v2_columns_are_append_only_too(db_session) -> None:
    symbol = _symbol()
    await store.insert_batch(db_session, _batch(symbol, now=_now()))
    await db_session.commit()
    with pytest.raises(DBAPIError):
        await db_session.execute(
            text("UPDATE public.level_plans SET horizon = 'long' WHERE symbol = :s"),
            {"s": symbol},
        )
    await db_session.rollback()


def _upbit_plan(symbol: str, cutoff: datetime, valid_until: datetime) -> rules.Plan:
    # ``_plan`` builds a KR plan and validates a KR symbol; relabel it afterwards.
    return replace(
        _plan(_symbol(), cutoff),
        symbol=symbol,
        market="upbit",
        quote_currency="KRW",
        state="active",
        reason_code=None,
        buy_limit_price=Decimal(100),
        buy_max_price=Decimal(101),
        sell_target_price=Decimal(110),
        stop_price=Decimal(90),
        invalidation_price=Decimal(92),
        quantity=Decimal(1),
        notional=Decimal(100),
        valid_until=valid_until,
    )


def _upbit_batch(
    plans: tuple[rules.Plan, ...], *, now: datetime, run: object
) -> MarketPlans:
    return replace(
        _batch(plans[0].symbol, now=now, plan=plans[0]),
        market="upbit",
        plans=plans,
        inputs={
            plan.symbol: {"scoring_run_id": str(run), "scoring_board": "buy"}
            for plan in plans
        },
    )


@pytest_asyncio.fixture
async def upbit_coverage_table(db_session):
    """Create the migration-only coverage table for one test and drop it after.

    The table must not outlive the test: the hk 7266 squeeze DB tests run that
    migration themselves and fail with DuplicateTableError if it already exists
    (red main d12fdf4).
    """
    from tests.services.retro_v1.test_session_observation_db import _create_table_sql

    table = "public.upbit_minute_collection_coverage"
    created = False
    if (
        await db_session.scalar(text("SELECT to_regclass(:name)"), {"name": table})
        is None
    ):
        await db_session.execute(
            text(_create_table_sql("20261129_hk7266_squeeze_timing.py", table))
        )
        await db_session.commit()
        created = True
    yield
    if created:
        await db_session.rollback()
        await db_session.execute(text(f"DROP TABLE IF EXISTS {table} CASCADE"))
        await db_session.commit()


async def _upbit_instrument(db_session, symbol: str) -> int:
    return (
        await db_session.execute(
            text("""
                INSERT INTO public.crypto_instruments
                    (venue, product, venue_symbol, base_asset, quote_asset, status)
                VALUES ('upbit', 'spot', :symbol, :base, 'KRW', 'active')
                ON CONFLICT (venue, product, venue_symbol)
                DO UPDATE SET venue_symbol = excluded.venue_symbol
                RETURNING id
            """),
            {"symbol": symbol, "base": symbol.removeprefix("KRW-")},
        )
    ).scalar_one()


async def _upbit_candle(
    db_session,
    instrument_id: int,
    start: datetime,
    *,
    low: int,
    high: int,
    ingested_at: datetime,
    source_event_at: datetime,
) -> None:
    await db_session.execute(
        text("""
            INSERT INTO public.crypto_candles_1m
                (instrument_id, time, open, high, low, close, base_volume, is_closed,
                 source, source_event_at, ingested_at)
            VALUES (:instrument_id, :start, 101, :high, :low, 101, 1, TRUE,
                    'upbit_rest_1m', :source_event_at, :ingested_at)
        """),
        {
            "instrument_id": instrument_id,
            "start": start,
            "low": low,
            "high": high,
            "source_event_at": source_event_at,
            "ingested_at": ingested_at,
        },
    )


async def _upbit_coverage(
    db_session, market: str, start: datetime, until: datetime, completed: datetime
) -> None:
    await db_session.execute(
        text("""
            INSERT INTO public.upbit_minute_collection_coverage
                (market, covered_from, covered_until, completed_at)
            VALUES (:market, :start, :until, :completed)
        """),
        {"market": market, "start": start, "until": until, "completed": completed},
    )


async def test_upbit_outcomes_need_published_coverage_through_the_event(
    db_session, upbit_coverage_table
):
    minute = timedelta(minutes=1)
    cutoff = _now().replace(second=0)
    expiry, evaluation = cutoff + 10 * minute, cutoff + 12 * minute
    run = uuid4()
    other = "KRW-" + uuid4().hex[:6].upper()
    plans = tuple(_upbit_plan(name, cutoff, expiry) for name in ("KRW-BTC", other))
    await store.insert_batch(db_session, _upbit_batch(plans, now=cutoff, run=run))
    for name in ("KRW-BTC", other):
        instrument = await _upbit_instrument(db_session, name)
        for index, low, high in [(0, 99, 106), (4, 101, 111), (7, 85, 106)]:
            start = cutoff + index * minute
            await _upbit_candle(
                db_session,
                instrument,
                start,
                low=low,
                high=high,
                ingested_at=start + minute,
                source_event_at=start + minute,
            )
    await _upbit_coverage(
        db_session, "KRW-BTC", cutoff, cutoff + 3 * minute, cutoff + 3 * minute
    )
    await db_session.commit()

    def rows(report):
        return {row.symbol: row for row in report.rows}

    # The collector is proven through minute 3 only: minute 4 may sit behind a
    # missed stretch, so it is not the first event, and expiry is not a miss.
    gap = rows(
        await outcomes.read_outcomes(
            db_session, "upbit", run_id=run, evaluated_at=evaluation
        )
    )
    held = gap["KRW-BTC"]
    assert (held.outcome, held.reason) == ("pending", "collection_gap")
    assert (held.touched_at, held.exit_at) == (cutoff, None)
    # No range was ever published for the other symbol.
    assert (gap[other].outcome, gap[other].reason) == (
        "pending",
        "collection_coverage_unproven",
    )

    # A range completed after the evaluation does not exist yet at that time.
    await _upbit_coverage(
        db_session,
        "KRW-BTC",
        cutoff + 3 * minute,
        cutoff + 11 * minute,
        evaluation + minute,
    )
    await db_session.commit()
    before = rows(
        await outcomes.read_outcomes(
            db_session, "upbit", run_id=run, evaluated_at=evaluation
        )
    )
    assert before["KRW-BTC"].reason == "collection_gap"

    after = rows(
        await outcomes.read_outcomes(
            db_session, "upbit", run_id=run, evaluated_at=evaluation + 2 * minute
        )
    )
    assert (after["KRW-BTC"].outcome, after["KRW-BTC"].reason) == ("target_hit", None)
    assert after["KRW-BTC"].exit_at == cutoff + 4 * minute
    assert after[other].reason == "collection_coverage_unproven"


async def test_upbit_candle_page_received_after_the_evaluation_is_not_used(
    db_session, upbit_coverage_table
):
    minute = timedelta(minutes=1)
    cutoff = _now().replace(second=0)
    expiry = cutoff + 10 * minute
    run = uuid4()
    plan = _upbit_plan("KRW-XRP", cutoff, expiry)
    await store.insert_batch(db_session, _upbit_batch((plan,), now=cutoff, run=run))
    instrument = await _upbit_instrument(db_session, "KRW-XRP")
    # The write transaction began at +1 min but the page was received at +9 min.
    await _upbit_candle(
        db_session,
        instrument,
        cutoff,
        low=99,
        high=106,
        ingested_at=cutoff + minute,
        source_event_at=cutoff + 9 * minute,
    )
    await _upbit_coverage(
        db_session, "KRW-XRP", cutoff, cutoff + 5 * minute, cutoff + 5 * minute
    )
    await _upbit_coverage(db_session, "KRW-XRP", cutoff + 5 * minute, expiry, expiry)
    await db_session.commit()

    early = await outcomes.read_outcomes(
        db_session, "upbit", run_id=run, evaluated_at=cutoff + 5 * minute
    )
    assert early.rows[0].outcome == "no_minute_bars"

    closed = await outcomes.read_outcomes(
        db_session, "upbit", run_id=run, evaluated_at=expiry
    )
    assert (closed.rows[0].outcome, closed.rows[0].touched_at) == (
        "expired_open",
        cutoff,
    )


async def test_later_pages_read_the_pinned_batch_after_a_newer_batch(
    db_session, upbit_coverage_table
):
    minute = timedelta(minutes=1)
    cutoff = _now().replace(second=0)
    evaluation = cutoff + 5 * minute
    run = uuid4()
    names = ["KRW-" + uuid4().hex[:6].upper() for _ in range(3)]
    plans = tuple(_upbit_plan(name, cutoff, cutoff + 7 * minute) for name in names)
    batch_a = await store.insert_batch(
        db_session, _upbit_batch(plans[:2], now=cutoff, run=run)
    )
    await db_session.commit()
    first = await outcomes.read_outcomes(
        db_session, "upbit", run_id=run, evaluated_at=evaluation, limit=1
    )
    assert (first.batch_id, first.total, first.next_offset) == (batch_a, 2, 1)

    # A batch with an earlier observation time commits after the first page.
    batch_b = await store.insert_batch(
        db_session, _upbit_batch(plans[2:], now=cutoff + minute, run=run)
    )
    await db_session.commit()
    pinned = await outcomes.read_outcomes(
        db_session,
        "upbit",
        run_id=run,
        batch_id=first.batch_id,
        evaluated_at=first.evaluated_at,
        limit=1,
        offset=1,
    )
    assert (pinned.batch_id, pinned.total, pinned.next_offset) == (batch_a, 2, None)
    assert pinned.rows[0].symbol == names[1]
    assert pinned.aggregate == first.aggregate

    unpinned = await outcomes.read_outcomes(
        db_session, "upbit", run_id=run, evaluated_at=evaluation, limit=1
    )
    assert (unpinned.batch_id, unpinned.total) == (None, 3)
    assert batch_b != batch_a


async def test_filtered_pages_are_pinned_by_the_evaluation_time_alone(
    db_session, upbit_coverage_table
):
    minute = timedelta(minutes=1)
    cutoff = _now().replace(second=0)
    evaluation = cutoff + 5 * minute
    run = uuid4()
    names = ["KRW-" + uuid4().hex[:6].upper() for _ in range(4)]
    plans = [_upbit_plan(name, cutoff, cutoff + 7 * minute) for name in names]
    await store.insert_batch(
        db_session, _upbit_batch(tuple(plans[:2]), now=cutoff, run=run)
    )
    await store.insert_batch(
        db_session, _upbit_batch((plans[2],), now=cutoff + minute, run=run)
    )
    await db_session.commit()
    first = await outcomes.read_outcomes(
        db_session, "upbit", run_id=run, evaluated_at=evaluation, limit=1
    )
    # Two batches: no single batch to name, so only the cutoff can pin the page.
    assert (first.batch_id, first.total, first.next_offset) == (None, 3, 1)

    # A batch observed after the first page's cutoff must not join page two.
    await store.insert_batch(
        db_session, _upbit_batch((plans[3],), now=cutoff + 10 * minute, run=run)
    )
    await db_session.commit()
    second = await outcomes.read_outcomes(
        db_session,
        "upbit",
        run_id=run,
        evaluated_at=first.evaluated_at,
        limit=1,
        offset=1,
    )
    assert (second.total, second.aggregate) == (3, first.aggregate)
    assert second.rows[0].symbol == names[1]

    later = await outcomes.read_outcomes(
        db_session, "upbit", run_id=run, evaluated_at=cutoff + 20 * minute
    )
    assert later.total == 4
