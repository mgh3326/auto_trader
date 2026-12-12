"""CI-only PostgreSQL verification of the screener's as-of input selection."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.services.kr_screener.catalog import PRESETS
from app.services.kr_screener.evaluation import evaluate
from app.services.kr_screener.inputs import _BARS, load_inputs


async def _install_operational_tables(db_session):
    from pathlib import Path
    from runpy import run_path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    revisions = Path(__file__).resolve().parents[3] / "alembic/versions"

    def install(connection):
        if connection.exec_driver_sql(
            "SELECT to_regclass('public.kr_on_demand_runs') IS NOT NULL"
        ).scalar_one():
            return
        connection.exec_driver_sql("CREATE SCHEMA IF NOT EXISTS research")
        with Operations.context(MigrationContext.configure(connection)):
            for revision in (
                "20261209_hk8611_market_temperature.py",
                "20261209_hk8614_kr_screener.py",
                "20261209_hk8615_kr_grades.py",
                "20261209_hk8628_technical_rating.py",
                "20261211_hk8727_kr_on_demand.py",
            ):
                run_path(str(revisions / revision))["upgrade"]()

    await (await db_session.connection()).run_sync(install)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_late_arrivals_and_revisions_are_excluded_before_selecting_latest(
    db_session,
):
    day = date(2090, 1, 5)
    cutoff = datetime(2090, 1, 6, tzinfo=UTC)
    before = cutoff - timedelta(hours=1)
    after = cutoff + timedelta(hours=1)
    for symbol, known in (("999991", before), ("999992", after)):
        await db_session.execute(
            text("""
            INSERT INTO public.kr_symbol_universe
                (symbol, name, exchange, security_type, nxt_eligible, is_active, created_at, updated_at)
            VALUES (:symbol, 'PIT test', 'KOSPI', 'STOCK', false, true, :known, :known)
        """),
            {"symbol": symbol, "known": known},
        )
    for observed, updated, per in (
        (day - timedelta(days=1), before, 5),
        (day, cutoff, 30),
        (day + timedelta(days=1), before, 60),
    ):
        await db_session.execute(
            text("""
            INSERT INTO public.market_valuation_snapshots
                (symbol, market, source, snapshot_date, per, roe, created_at, computed_at, updated_at)
            VALUES ('999991', 'kr', 'naver_finance', :day, :per, 20, :known, :known, :updated)
        """),
            {"day": observed, "per": per, "known": before, "updated": updated},
        )
    await db_session.execute(
        text("""
        INSERT INTO public.krx_official_daily
            (symbol, session_date, market, market_cap, source, first_received_at)
        VALUES ('999991', :day, 'kospi', 1000000, 'krx_open_api', :known)
    """),
        {"day": day, "known": before},
    )
    preset = PRESETS["low_per_high_roe"]
    completion = text("""
        INSERT INTO public.krx_official_daily_market_completions
            (session_date, market, first_received_at, row_count, rejected_count)
        VALUES (:day, :market, :known, 1, 0)
    """)
    await db_session.execute(
        completion, {"day": day, "market": "kospi", "known": before}
    )
    await db_session.execute(
        completion, {"day": day, "market": "kosdaq", "known": cutoff}
    )
    incomplete = await load_inputs(db_session, day, cutoff, (preset,))
    assert incomplete.unavailable_reason == "official_market_cap_unavailable"
    await db_session.execute(
        completion, {"day": day, "market": "kosdaq", "known": before}
    )
    result = await load_inputs(db_session, day, cutoff, (preset,))
    assert "999992" not in result.universe
    assert result.universe["999991"]["per"] == Decimal("5")
    assert result.basis["market_valuation_snapshots"] == before.isoformat()
    assert evaluate(preset, result.universe).decisions["999991"].status == "passed"
    await db_session.execute(
        text("""
        UPDATE public.kr_symbol_universe
        SET toss_master_updated_at = :after, updated_at = :after
        WHERE symbol = '999991'
        """),
        {"after": after},
    )
    refreshed = await load_inputs(db_session, day, cutoff, (preset,))
    assert refreshed.unavailable_reason == "universe_coverage_unavailable"
    assert not refreshed.universe
    await db_session.rollback()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_candle_uses_the_first_revision_at_or_after_exclusive_cutoff(db_session):
    moment = datetime(2090, 1, 5, tzinfo=UTC)
    received = moment + timedelta(days=1)
    cutoff = received + timedelta(hours=2)
    later = cutoff + timedelta(hours=1)
    await db_session.execute(
        text("""
        INSERT INTO public.kr_candles_1d
            (time, symbol, venue, open, high, low, close, volume, value, source, ingested_at, first_received_at)
        VALUES (:moment, '999994', 'KRX', 125, 125, 125, 125, 25, 3125, 'kis', :later, :received)
    """),
        {"moment": moment, "later": later, "received": received},
    )
    for observed, old_at, old, new in (
        (cutoff, received, 100, 110),
        (later, cutoff, 110, 125),
    ):
        await db_session.execute(
            text("""
            INSERT INTO public.kr_candles_1d_revisions (
                time, symbol, venue, prev_open, prev_high, prev_low, prev_close, prev_volume,
                prev_value, prev_source, prev_ingested_at, new_open, new_high, new_low, new_close,
                new_volume, new_value, new_source, observed_at, batch_id, kind
            ) VALUES (
                :moment, '999994', 'KRX', :old, :old, :old, :old, 20, 2000, 'kis', :old_at,
                :new, :new, :new, :new, 25, 3125, 'kis', :observed, 'hk8614-test', 'change'
            )
        """),
            {
                "moment": moment,
                "old": old,
                "new": new,
                "old_at": old_at,
                "observed": observed,
            },
        )
    result = await db_session.execute(
        _BARS,
        {
            "symbols": ["999994"],
            "bar_start": moment,
            "bar_end": moment + timedelta(days=1),
            "cutoff": cutoff,
        },
    )
    row = result.mappings().one()
    assert (row["close"], row["volume"], row["known_at"]) == (
        Decimal(100),
        Decimal(20),
        received,
    )
    await db_session.rollback()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_published_run_cannot_gain_rows_in_a_later_transaction(db_session):
    from sqlalchemy.exc import DBAPIError

    from app.services.kr_screener.inputs import SessionInputs
    from app.services.kr_screener.store import persist, read_runs

    await _install_operational_tables(db_session)
    preset = PRESETS["low_per_high_roe"]
    day = date(2090, 1, 6)
    cutoff = datetime(2090, 1, 7, tzinfo=UTC)
    values = {
        "000001": {"per": Decimal(5), "roe": Decimal(20), "market_cap": Decimal(100)}
    }
    run_id = await persist(
        db_session,
        SessionInputs(day, cutoff, values, {}),
        evaluate(preset, values),
        computed_at=cutoff,
    )
    await db_session.commit()
    with pytest.raises(DBAPIError, match="publication transaction"):
        async with db_session.begin_nested():
            await db_session.execute(
                text("""
                INSERT INTO public.kr_screener_rows (run_id, symbol, rank, metric_values)
                VALUES (:id, '000003', 2, '{}')
            """),
                {"id": run_id},
            )
    run = next(
        row
        for row in await read_runs(db_session, preset.id, day)
        if row["id"] == run_id
    )
    assert run["passed"] == 1
    assert [row["rank"] for row in run["rows"]] == [1]
    await db_session.rollback()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_grade_preset_uses_only_valuations_known_before_cutoff(
    db_session, monkeypatch
):
    day = date(2090, 1, 5)
    cutoff = datetime(2090, 1, 6, tzinfo=UTC)
    before = cutoff - timedelta(hours=1)
    monkeypatch.setattr(
        "app.services.kr_screener.inputs.trading_sessions_in_range",
        lambda market, start, end: [day],
    )
    sector = (
        await db_session.execute(
            text("""
                INSERT INTO public.symbol_sectors
                    (market, source, source_key, name_kr, created_at, updated_at)
                VALUES ('kr', 'naver_upjong', 'fixture-8615', '등급 테스트', :before, :before)
                RETURNING id
            """),
            {"before": before},
        )
    ).scalar_one()
    for index in range(1, 6):
        symbol = f"9988{index:02d}"
        args = {
            "symbol": symbol,
            "sector": sector,
            "before": before,
            "older_day": day - timedelta(days=1),
            "day": day,
            "cutoff": cutoff,
            "valuation": index,
        }
        await db_session.execute(
            text("""
                INSERT INTO public.kr_symbol_universe
                    (symbol, name, exchange, security_type, nxt_eligible, is_active,
                     sector_id, sector_updated_at, created_at, updated_at)
                VALUES (:symbol, 'Grade PIT', 'KOSPI', 'STOCK', false, true,
                        :sector, :before, :before, :before)
            """),
            args,
        )
        await db_session.execute(
            text("""
                INSERT INTO public.market_valuation_snapshots
                    (symbol, market, source, snapshot_date, per, pbr, created_at, computed_at, updated_at)
                VALUES (:symbol, 'kr', 'naver_finance', :older_day, :valuation, :valuation,
                        :before, :before, :before),
                       (:symbol, 'kr', 'naver_finance', :day, 6 - :valuation, 6 - :valuation,
                        :cutoff, :cutoff, :cutoff)
            """),
            args,
        )
    result = await load_inputs(db_session, day, cutoff, (), grades=True)
    rows = {row.symbol: row for row in result.grades}
    assert rows["998801"].points["value_grade"] == 100
    assert rows["998805"].points["value_grade"] == 0
    assert rows["998801"].letters["value_grade"] == "A+"
    assert rows["998801"].reasons["growth_grade"] == "missing_inputs"
    assert result.basis["market_valuation_snapshots"] == before.isoformat()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_grade_run_publishes_once_and_rejects_later_mutation(db_session):
    from sqlalchemy.exc import DBAPIError

    from app.services.kr_screener.grades import compute_grades
    from app.services.kr_screener.inputs import SessionInputs
    from app.services.kr_screener.store import persist_grades, read_grade_run

    await _install_operational_tables(db_session)
    day = date(2090, 5, 2)
    cutoff = datetime(2090, 5, 3, tzinfo=UTC)
    values = {"000001": {"sector": "작은 업종"}}
    inputs = SessionInputs(
        day, cutoff, values, {}, grades=tuple(compute_grades(values))
    )
    run_id = await persist_grades(db_session, inputs, computed_at=cutoff)
    extra_row = text("""
        INSERT INTO public.kr_grade_rows
            (run_id, symbol, ordinal, points, letters, missing_inputs, reasons)
        VALUES (:id, '000002', :ordinal, '{}', '{}', '{}', '{}')
    """)
    # Fire the parent's deferred completeness check while the run is complete.
    await db_session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
    for ordinal, message in ((2, "ordinal exceeds"), (1, "unique constraint")):
        with pytest.raises(DBAPIError, match=message):
            async with db_session.begin_nested():
                await db_session.execute(extra_row, {"id": run_id, "ordinal": ordinal})
    await db_session.commit()
    with pytest.raises(DBAPIError, match="publication transaction"):
        async with db_session.begin_nested():
            await db_session.execute(extra_row, {"id": run_id, "ordinal": 2})
    for statement, message in (
        (
            "UPDATE public.kr_grade_runs SET row_count = 2 WHERE id = :id",
            "append-only",
        ),
        ("DELETE FROM public.kr_grade_rows WHERE run_id = :id", "append-only"),
    ):
        with pytest.raises(DBAPIError, match=message):
            async with db_session.begin_nested():
                await db_session.execute(text(statement), {"id": run_id})
    run = await read_grade_run(db_session, day)
    assert run is not None and run["id"] == run_id and run["row_count"] == 1
    assert run["rows"][0]["reasons"]["value_grade"] == "small_sector"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_latest_flow_day_is_selected_from_eligible_symbols_only(db_session):
    from app.services.kr_screener.inputs import _FLOW

    day = date(2090, 1, 5)
    previous = day - timedelta(days=1)
    cutoff = datetime(2090, 1, 6, tzinfo=UTC)
    known = cutoff - timedelta(hours=1)
    for symbol, observed, shares in (("999991", previous, 10), ("999992", day, 50)):
        await db_session.execute(
            text("""
                INSERT INTO public.investor_flow_snapshots
                (market, symbol, snapshot_date, source, foreign_net, close,
                 double_buy, double_sell, created_at, collected_at, updated_at)
                VALUES ('kr', :symbol, :observed, 'naver_finance', :shares, 100,
                        false, false, :known, :known, :known)
            """),
            {"symbol": symbol, "observed": observed, "shares": shares, "known": known},
        )
    rows = await db_session.execute(
        _FLOW,
        {
            "symbols": ["999991"],
            "day": day,
            "previous_day": previous,
            "flow_start": previous,
            "cutoff": cutoff,
        },
    )
    row = rows.mappings().one()
    assert row["flow_day"] == row["snapshot_date"] == previous
    assert row["symbol"] == "999991"
    assert row["foreign_net"] == 10
    await db_session.rollback()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_fnguide_page_commit_must_precede_cutoff_before_latest_selection(
    db_session,
):
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.services.financial_data.facts import StatementFact
    from app.services.financial_data.writer import FinancialDataWriter
    from app.services.fnguide_consensus.parser import ParsedPage
    from app.services.kr_screener.inputs import _FNGUIDE, read_input_freshness

    day = date(2090, 1, 6)
    # Insert-only table: a symbol of its own per run instead of cleaning up.
    symbol = str(__import__("random").SystemRandom().randrange(100000, 999999))
    async with AsyncSession(bind=db_session.bind) as reader:
        tracks_commits = (
            await reader.execute(
                text("SELECT current_setting('track_commit_timestamp')")
            )
        ).scalar_one() == "on"

        async def clock():
            return (await reader.execute(text("SELECT clock_timestamp()"))).scalar_one()

        async def read_visible(cutoff):
            result = await reader.execute(
                _FNGUIDE, {"day": day, "symbols": [symbol], "cutoff": cutoff}
            )
            return [row["value"] for row in result.mappings()]

        async def write_page(observed, amount):
            writer = FinancialDataWriter(db_session)
            await writer.write_page(
                ParsedPage(
                    symbol=symbol,
                    page="Finance",
                    observed_date=observed,
                    fetched_at=await clock() - timedelta(minutes=1),
                    source_url=f"https://wcomp.fnguide.com/CompanyInfo/Finance?cmp_cd={symbol}",
                    page_title=None,
                    company_name=None,
                    status="parsed",
                    reason=None,
                    values=[],
                    reports=[],
                    statements=[
                        StatementFact(
                            category="income",
                            account_code="",
                            account_name="영업이익",
                            account_group="",
                            qualifier="",
                            period_end=date(2089, 12, 31),
                            period_scope="annual",
                            period_label="2089/12",
                            value=Decimal(amount),
                            value_reason=None,
                            unit=None,
                            digit=None,
                            line_level=None,
                            parent_account_code=None,
                            line_seq=None,
                        )
                    ],
                )
            )

        await write_page(day - timedelta(days=1), "10")
        await db_session.commit()
        await write_page(day, "20")
        before_commit = await clock()
        expected = [Decimal("10")] if tracks_commits else []
        assert await read_visible(before_commit) == expected
        await db_session.commit()
        assert await read_visible(before_commit) == expected
        freshness = await read_input_freshness(reader, day, before_commit)
        assert freshness["fnguide_latest_observed_date"]["Finance"] == (
            (day - timedelta(days=1)).isoformat() if tracks_commits else None
        )
        assert await read_visible(await clock()) == (
            [Decimal("20")] if tracks_commits else []
        )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_postgres_locks_pending_run_and_commits_one_result(
    db_session, monkeypatch
):
    import asyncio
    from uuid import uuid4

    from app.services import kr_on_demand

    await _install_operational_tables(db_session)
    day = date(2090, 5, 2)
    cutoff = datetime(2090, 5, 3, tzinfo=UTC)
    run = kr_on_demand.Run("low_per_high_roe", day, cutoff)
    started, release = asyncio.Event(), asyncio.Event()
    stored_id = uuid4()
    writes = 0

    async def produce(db, runs, latest):
        nonlocal writes
        writes += 1
        started.set()
        await release.wait()
        return {run.id: {"status": "computed", "stored_run_id": stored_id}}

    async def freshness(*args):
        return {}

    monkeypatch.setattr(kr_on_demand, "_produce", produce)
    monkeypatch.setattr(kr_on_demand, "read_input_freshness", freshness)
    receipts = await kr_on_demand.register(db_session, [run])
    assert receipts[0]["status"] == "pending"
    writer = asyncio.create_task(kr_on_demand.process([run], day))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        await asyncio.wait_for(kr_on_demand.process([run], day), timeout=5)
        assert (await kr_on_demand.register(db_session, [run])) == receipts
    finally:
        release.set()
        await writer
    replay = (await kr_on_demand.register(db_session, [run]))[0]
    assert replay["run_id"] == run.id
    assert replay["stored_run_id"] == str(stored_id)
    assert replay["status"] == "computed"
    assert writes == 1


@pytest.mark.integration
@pytest.mark.asyncio
async def test_old_image_writers_and_readers_work_through_compatibility_views(
    db_session, monkeypatch
):
    from uuid import uuid4

    from app.services import kr_market_temperature, technical_rating_store
    from app.services.kr_screener import store
    from app.services.kr_screener.inputs import SessionInputs

    await _install_operational_tables(db_session)
    day = date(2091, 5, 7)
    cutoff = datetime(2091, 5, 8, tzinfo=UTC)
    run_id = uuid4()
    preset = PRESETS["low_per_high_roe"]
    values = {
        "000001": {"per": Decimal(5), "roe": Decimal(20), "market_cap": Decimal(100)}
    }

    def legacy(statement):
        return text(str(statement).replace("public.", "research.")).bindparams(
            *statement._bindparams.values()
        )

    params = {
        "session_date": day,
        "computed_at": cutoff,
        "basis": "{}",
        "cutoff": cutoff,
        "id": run_id,
    }
    summary = evaluate(
        preset, SessionInputs(day, cutoff, values, {}).universe
    ).summary()
    await db_session.execute(
        legacy(store._INSERT_RUN),
        {
            **params,
            **summary,
            "undeterminable": "{}",
            "missing_metrics": "[]",
            "caveats": "{}",
        },
    )
    await db_session.execute(
        legacy(store._INSERT_ROWS),
        {
            "run_id": run_id,
            "symbol": "000001",
            "rank": 1,
            "metric_values": "{}",
        },
    )
    from app.services.kr_screener.grades import compute_grades

    for name in (
        "_INSERT_GRADE_RUN",
        "_INSERT_GRADE_ROWS",
        "_READ_GRADE_RUN",
        "_READ_GRADE_ROWS",
    ):
        monkeypatch.setattr(store, name, legacy(getattr(store, name)))
    grade_inputs = SessionInputs(
        day, cutoff, values, {}, grades=tuple(compute_grades(values))
    )
    grade_id = await store.persist_grades(db_session, grade_inputs, computed_at=cutoff)
    grade = await store.read_grade_run(db_session, day)
    assert grade["id"] == grade_id
    assert grade["rows"][0]["symbol"] == "000001"

    await db_session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
    stored = await db_session.execute(
        legacy(store._READ_RUNS), {"day": day, "preset": preset.id}
    )
    assert stored.mappings().one()["id"] == run_id

    temperature = dict.fromkeys(
        (
            "long_trend",
            "short_trend",
            "rising_share",
            "near_high",
            "overheat_minus_oversold",
            "composite",
        )
    )
    temperature.update(
        session_date=day,
        definition_version=kr_market_temperature.DEFINITION_VERSION,
        counts="{}",
        composite_basis="test",
        computed_at=cutoff,
        input_basis_at=cutoff,
        backfilled=True,
    )
    insert_temperature = legacy(kr_market_temperature._INSERT)
    assert (
        await db_session.execute(insert_temperature, temperature)
    ).scalar_one() == day
    assert (
        await db_session.execute(insert_temperature, temperature)
    ).scalar_one_or_none() is None

    rating = {
        "market": "kr",
        "symbol": "000001",
        "listing": "KRX",
        "session_date": day,
        "definition_version": technical_rating_store.DEFINITION_VERSION,
        "input_basis_at": cutoff,
        "rating_all": None,
        "rating_ma": None,
        "rating_other": None,
        "votes": {},
        "missing_reasons": {},
    }
    insert_rating = legacy(technical_rating_store._INSERT)
    await db_session.execute(insert_rating, rating)
    await db_session.execute(insert_rating, rating)
    rows = await db_session.execute(
        legacy(technical_rating_store._READ),
        {
            "day": day,
            "market": "kr",
            "version": technical_rating_store.DEFINITION_VERSION,
            "symbol": None,
        },
    )
    assert rows.mappings().one()["symbol"] == "000001"


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("result", [None, '{"status":"not_computable"}'])
async def test_downgrade_refuses_pending_and_completed_receipts(db_session, result):
    from pathlib import Path
    from runpy import run_path
    from uuid import uuid4

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy.exc import DBAPIError

    await _install_operational_tables(db_session)
    id_ = uuid4()
    await db_session.execute(
        text("""
            INSERT INTO public.kr_on_demand_runs
                (id, run_key, attempt, producer, definition_version, session_date, result)
            VALUES (:id, :id, 1, 'temperature', 'v1', DATE '2091-05-07', CAST(:result AS jsonb))
        """),
        {"id": id_, "result": result},
    )
    revision = (
        Path(__file__).resolve().parents[3]
        / "alembic/versions/20261211_hk8727_kr_on_demand.py"
    )

    def downgrade(connection):
        with Operations.context(MigrationContext.configure(connection)):
            run_path(str(revision))["downgrade"]()

    with pytest.raises(DBAPIError, match="kr_on_demand_runs contains receipts"):
        async with db_session.begin_nested():
            await (await db_session.connection()).run_sync(downgrade)
    remaining = await db_session.execute(
        text("SELECT id FROM public.kr_on_demand_runs WHERE id = :id"), {"id": id_}
    )
    assert remaining.scalar_one() == id_
