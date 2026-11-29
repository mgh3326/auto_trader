"""Exercise the hk 7266 timing protocol against PostgreSQL in CI."""

from __future__ import annotations

import runpy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.minute_candles.upbit_collector import collect_upbit_minute_candles
from app.services.minute_candles.upbit_public import Candle, CandlePage
from app.services.upbit_squeeze_shadow import recorder, writer
from app.services.upbit_squeeze_shadow.rules import BAR, HISTORY, MINUTE, utc_floor

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

VERSIONS = Path(__file__).resolve().parents[1] / "alembic" / "versions"
BARS = "research.upbit_squeeze_shadow_bars"
ADMISSIONS = "research.upbit_squeeze_shadow_admissions"
COVERAGE = "public.upbit_minute_collection_coverage"
OUTCOMES = "research.upbit_squeeze_shadow_outcomes"
CLOSURE = "research.upbit_squeeze_shadow_closure"
OPENED = datetime(2026, 11, 29, 12, tzinfo=UTC)
MARKET = "KRW-BTC"


def _upgrade(sync_conn) -> None:
    with Operations.context(MigrationContext.configure(sync_conn)):
        for path in (
            "20261129_hk7246_upbit_squeeze_shadow.py",
            "20261129_hk7266_squeeze_timing.py",
            "20261129_hk7303_squeeze_v4.py",
        ):
            runpy.run_path(str(VERSIONS / path))["upgrade"]()


@pytest_asyncio.fixture
async def timing_session():
    from app.core.db import engine
    from tests._run_owned_database import validate_run_owned_database_url

    validate_run_owned_database_url(engine.url)
    async with engine.connect() as connection:
        try:
            # Session-local clock to exercise the registered historical boundaries
            # on any CI date, including defaults embedded by migration DDL.
            await connection.execute(text("CREATE SCHEMA hk7266_test_clock"))
            await connection.execute(
                text("""
                CREATE FUNCTION hk7266_test_clock.clock_timestamp() RETURNS timestamptz
                LANGUAGE sql VOLATILE
                AS $$
                    SELECT coalesce(
                        nullif(current_setting('hk7266.clock_at', true), '')::timestamptz,
                        pg_catalog.clock_timestamp()
                    )
                $$
            """)
            )
            await connection.execute(
                text("SET LOCAL search_path = hk7266_test_clock, pg_catalog, public")
            )
            await connection.run_sync(_upgrade)
            for function in (
                "activate_upbit_squeeze()",
                "close_upbit_squeeze()",
                "admit_upbit_squeeze(text[])",
            ):
                await connection.execute(
                    text(
                        f"ALTER FUNCTION research.{function} SET search_path = hk7266_test_clock, pg_catalog"
                    )
                )
            async with AsyncSession(
                bind=connection, join_transaction_mode="create_savepoint"
            ) as session:
                yield session
        finally:
            await connection.rollback()


async def _set_clock(session: AsyncSession, value: datetime) -> None:
    await session.execute(
        text("SELECT set_config('hk7266.clock_at', :value, true)"),
        {"value": value.isoformat()},
    )


def _decision(opened: datetime, state: str = "ON") -> dict[str, object]:
    close = opened + BAR
    return {
        "market": MARKET,
        "exploratory": False,
        "bar_open_at": opened,
        "bar_close_at": close,
        "state": state,
        "unknown_reason": "missing_minutes" if state == "UNKNOWN" else None,
        "bb_lower": Decimal(99),
        "bb_upper": Decimal(101),
        "kc_lower": Decimal(98),
        "kc_upper": Decimal(102),
        "prior_realized_variance": Decimal(0),
        "window_end": recorder.WINDOW_END,
    }


async def test_admission_stamps_after_commit_and_rejects_a_delayed_commit(
    timing_session,
):
    await _set_clock(timing_session, recorder.EARLIEST_START)
    assert (await recorder.activate(timing_session)) == {"markets": []}
    before_deadline = OPENED + 2 * BAR - timedelta(seconds=1)
    await _set_clock(timing_session, before_deadline)
    await writer.insert_bar(timing_session, _decision(OPENED))
    # The first transaction commits only at the original label start and deadline.
    deadline = OPENED + 2 * BAR
    await _set_clock(timing_session, deadline)
    await timing_session.commit()
    await writer.admit_committed(timing_session, markets=[MARKET])
    assert (
        await timing_session.execute(text(f"SELECT count(*) FROM {ADMISSIONS}"))
    ).scalar_one() == 0

    next_open = OPENED + BAR
    await writer.insert_bar(timing_session, _decision(next_open))
    await timing_session.commit()
    admitted = deadline + timedelta(seconds=1)
    await _set_clock(timing_session, admitted)
    await writer.admit_committed(timing_session, markets=[MARKET])
    receipt = (
        await timing_session.execute(
            text(f"SELECT received_at, label_start_at FROM {ADMISSIONS}")
        )
    ).one()
    assert tuple(receipt) == (admitted, deadline + MINUTE)


async def test_v4_window_admits_receipts_after_the_v3_end(timing_session):
    # Between 2027-01-24 (manifest v3 end) and 2027-02-01 (manifest v4 end).
    late_open = datetime(2027, 1, 25, 12, tzinfo=UTC)
    deadline = late_open + BAR
    await _set_clock(timing_session, recorder.EARLIEST_START)
    await recorder.activate(timing_session)
    await _set_clock(timing_session, deadline)
    await writer.insert_bar(timing_session, _decision(late_open))
    await timing_session.commit()
    await _set_clock(timing_session, deadline + timedelta(seconds=1))
    await writer.admit_committed(timing_session, markets=[MARKET])
    assert (
        await timing_session.execute(text(f"SELECT count(*) FROM {ADMISSIONS}"))
    ).scalar_one() == 1


async def test_v4_admissions_table_still_rejects_out_of_slot_receipts(timing_session):
    await _set_clock(timing_session, recorder.EARLIEST_START)
    await recorder.activate(timing_session)
    await _set_clock(timing_session, OPENED + 2 * BAR)
    await writer.insert_bar(timing_session, _decision(OPENED))
    await timing_session.commit()
    # 45 minutes after the bar opened is outside its 15-minute receipt slot
    # [open+15m, open+30m); only the bar-timing clause can reject it.
    late = OPENED + 3 * BAR
    with pytest.raises(DBAPIError, match="check constraint"):
        async with timing_session.begin_nested():
            await timing_session.execute(
                text(f"""
                INSERT INTO {ADMISSIONS} (
                    market, bar_open_at, received_at, label_start_at, is_release
                ) VALUES (:market, :opened, :late, :label, false)
            """),
                {
                    "market": MARKET,
                    "opened": OPENED,
                    "late": late,
                    "label": late,
                },
            )


async def test_late_decision_cannot_enter_earlier_label(timing_session):
    await _set_clock(timing_session, recorder.EARLIEST_START)
    await recorder.activate(timing_session)
    late = OPENED + timedelta(minutes=45)
    await _set_clock(timing_session, late)
    await writer.insert_bar(timing_session, _decision(OPENED, "OFF"))
    await timing_session.commit()
    await writer.admit_committed(timing_session, markets=[MARKET])
    assert (
        await timing_session.execute(text(f"SELECT count(*) FROM {ADMISSIONS}"))
    ).scalar_one() == 0


async def test_conflicting_decision_returns_immutable_winning_state(timing_session):
    await _set_clock(timing_session, OPENED + timedelta(minutes=16, seconds=30))
    winning, inserted = await writer.insert_bar(
        timing_session, _decision(OPENED, "UNKNOWN")
    )
    assert inserted
    attempted, inserted = await writer.insert_bar(
        timing_session, _decision(OPENED, "ON")
    )
    assert not inserted
    assert tuple(attempted) == tuple(winning) == (OPENED, "UNKNOWN", False)


class _DenseUpbit:
    """Return the newest twenty historical candles strictly before the cursor."""

    def markets(self) -> list[str]:
        return [MARKET]

    def top_by_trade_value(self, available: list[str], limit: int) -> list[str]:
        return available[:limit]

    def candles(self, market: str, before: datetime) -> CandlePage:
        if market != MARKET:
            return CandlePage((), before)
        latest = utc_floor(before - timedelta(microseconds=1), 60)
        return CandlePage(
            tuple(
                Candle(
                    market,
                    latest - offset * MINUTE,
                    Decimal(100),
                    Decimal(101),
                    Decimal(99),
                    Decimal(100),
                    Decimal(1),
                    Decimal(100),
                )
                for offset in range(20)
            ),
            before,
        )


async def _no_holdings() -> set[str]:
    return set()


async def _btc_instrument(session: AsyncSession) -> int:
    return (
        await session.execute(
            text("""
                INSERT INTO public.crypto_instruments
                    (venue, product, venue_symbol, base_asset, quote_asset, status)
                VALUES ('upbit', 'spot', 'KRW-BTC', 'BTC', 'KRW', 'active')
                ON CONFLICT (venue, product, venue_symbol)
                DO UPDATE SET venue_symbol = excluded.venue_symbol
                RETURNING id
            """)
        )
    ).scalar_one()


async def test_capped_collector_leaves_partial_label_pending(
    timing_session, monkeypatch
):
    monkeypatch.setattr("app.services.minute_candles.upbit_collector.PAGE_SIZE", 20)
    monkeypatch.setattr(
        "app.services.minute_candles.upbit_collector.MAX_PAGES_PER_MARKET", 2
    )

    await _set_clock(timing_session, recorder.EARLIEST_START)
    await recorder.activate(timing_session)
    receipt_at = OPENED + timedelta(minutes=16, seconds=30)
    label_start = OPENED + timedelta(minutes=17)
    await _set_clock(timing_session, receipt_at)
    await writer.insert_bar(timing_session, _decision(OPENED))
    await timing_session.commit()
    await writer.admit_committed(timing_session, markets=[MARKET])
    assert (
        await timing_session.execute(text(f"SELECT label_start_at FROM {ADMISSIONS}"))
    ).scalar_one() == label_start

    instrument_id = await _btc_instrument(timing_session)
    previous_minute = label_start - MINUTE
    await timing_session.execute(
        text("""
            INSERT INTO public.crypto_candles_1m
                (instrument_id, time, open, high, low, close, base_volume, source)
            VALUES (:instrument_id, :minute, 100, 101, 99, 100, 1, 'upbit_rest_1m')
        """),
        {"instrument_id": instrument_id, "minute": previous_minute},
    )
    await timing_session.execute(
        text(f"""
            INSERT INTO {COVERAGE} (market, covered_from, covered_until, completed_at)
            VALUES ('KRW-BTC', :start, :until, :complete)
        """),
        {"start": previous_minute, "until": label_start, "complete": label_start},
    )
    await timing_session.commit()

    now = label_start + timedelta(minutes=61, seconds=2)
    await _set_clock(timing_session, now)
    for expected_count in (0, 1):
        result = await collect_upbit_minute_candles(
            session=timing_session,
            data=_DenseUpbit(),
            held_markets_loader=_no_holdings,
            now=now,
            top_n=0,
            dry_run=False,
        )
        btc = next(item for item in result.markets if item.market == MARKET)
        assert btc.status == "ok", btc.error
        await recorder.run_once(timing_session, markets=[MARKET], commit=True, now=now)
        assert (
            await timing_session.execute(text(f"SELECT count(*) FROM {OUTCOMES}"))
        ).scalar_one() == expected_count

    assert (
        await timing_session.execute(text(f"SELECT realized_variance FROM {OUTCOMES}"))
    ).scalar_one() == Decimal(0)


async def test_complete_warmup_short_bar_contributes_across_invocations(timing_session):
    activation = OPENED + (HISTORY - 2) * BAR
    await _set_clock(timing_session, recorder.EARLIEST_START)
    await recorder.activate(timing_session)
    instrument_id = await _btc_instrument(timing_session)
    first = OPENED
    for end in (activation + BAR, activation + 2 * BAR):
        received = end + timedelta(seconds=2)
        await _set_clock(timing_session, received)
        await timing_session.execute(
            text("""
                INSERT INTO public.crypto_candles_1m
                    (instrument_id, time, open, high, low, close, base_volume, source)
                SELECT :instrument_id, time, 100, 101, 99, 100, 1, 'upbit_rest_1m'
                FROM generate_series(
                    CAST(:start AS timestamptz),
                    CAST(:until AS timestamptz) - interval '1 minute',
                    interval '1 minute'
                ) AS minutes(time)
            """),
            {"instrument_id": instrument_id, "start": first, "until": end},
        )
        await timing_session.execute(
            text(f"""
                INSERT INTO {COVERAGE} (market, covered_from, covered_until, completed_at)
                VALUES ('KRW-BTC', :start, :until, :complete)
            """),
            {"start": first, "until": end, "complete": received},
        )
        await recorder.run_once(timing_session, markets=[MARKET], commit=True)
        first = end

    decisions = (
        await timing_session.execute(
            text(f"""
            SELECT state, unknown_reason, is_release FROM {BARS}
            WHERE bar_open_at >= :start ORDER BY bar_open_at
        """),
            {"start": activation},
        )
    ).all()
    assert decisions == [("UNKNOWN", "warmup_short", False), ("ON", None, False)]


async def test_uncertified_initial_slot_stays_pending_while_later_slot_is_recorded(
    timing_session,
):
    await _set_clock(timing_session, recorder.EARLIEST_START)
    await recorder.activate(timing_session)
    await _btc_instrument(timing_session)

    next_bar = OPENED + BAR
    covered_until = next_bar + BAR
    received = covered_until + timedelta(seconds=2)
    await _set_clock(timing_session, received)
    await timing_session.execute(
        text(f"""
            INSERT INTO {COVERAGE} (market, covered_from, covered_until, completed_at)
            VALUES ('KRW-BTC', :start, :until, :complete)
        """),
        {"start": next_bar, "until": covered_until, "complete": received},
    )
    await recorder.run_once(timing_session, markets=[MARKET], commit=True)

    decisions = (
        await timing_session.execute(
            text(f"SELECT bar_open_at, state, unknown_reason FROM {BARS}")
        )
    ).all()
    assert decisions == [(next_bar, "UNKNOWN", "missing_minutes")]


async def test_window_closes_at_fixed_exclusive_end(timing_session):
    await _set_clock(timing_session, recorder.EARLIEST_START)
    await recorder.activate(timing_session)
    await _set_clock(timing_session, recorder.WINDOW_END - timedelta(microseconds=1))
    await recorder.run_once(timing_session, markets=[MARKET], commit=True)
    assert (
        await timing_session.execute(text(f"SELECT count(*) FROM {CLOSURE}"))
    ).scalar_one() == 0

    await _set_clock(timing_session, recorder.WINDOW_END)
    await recorder.run_once(timing_session, markets=[MARKET], commit=True)
    assert tuple(
        (
            await timing_session.execute(
                text(f"SELECT closed_at, status FROM {CLOSURE}")
            )
        ).one()
    ) == (recorder.WINDOW_END, "INSUFFICIENT_SAMPLE")


async def test_activation_receipt_survives_retry_and_rejects_mutation(timing_session):
    activated = recorder.EARLIEST_START
    await _set_clock(timing_session, activated)
    await recorder.activate(timing_session)
    await _set_clock(timing_session, activated + BAR)
    await recorder.activate(timing_session)
    activation = "research.upbit_squeeze_shadow_activation"
    assert (
        await timing_session.execute(text(f"SELECT activated_at FROM {activation}"))
    ).scalar_one() == activated
    with pytest.raises(DBAPIError, match="append-only"):
        async with timing_session.begin_nested():
            await timing_session.execute(text(f"DELETE FROM {activation}"))


async def test_activation_at_the_v4_cutoff_is_inclusive(timing_session):
    await _set_clock(timing_session, recorder.ACTIVATION_CUTOFF)
    report = await recorder.activate(timing_session)
    assert recorder.operational_summary(report)["status"] == "ok"
    assert (
        await timing_session.execute(
            text("SELECT activated_at FROM research.upbit_squeeze_shadow_activation")
        )
    ).scalar_one() == recorder.ACTIVATION_CUTOFF


async def test_late_activation_refuses_collection_and_closes_without_a_look(
    timing_session,
):
    await _set_clock(timing_session, recorder.ACTIVATION_CUTOFF + MINUTE)
    report = await recorder.activate(timing_session)
    assert recorder.operational_summary(report)["error"] == "activation_cutoff_missed"
    await _set_clock(timing_session, recorder.WINDOW_END)
    await recorder.run_once(timing_session, markets=[MARKET], commit=True)
    assert (
        await timing_session.execute(text(f"SELECT status FROM {CLOSURE}"))
    ).scalar_one() == "INSUFFICIENT_SAMPLE"


async def test_window_end_prevents_a_new_coverage_decision(timing_session):
    await _set_clock(timing_session, recorder.EARLIEST_START)
    await recorder.activate(timing_session)
    await _btc_instrument(timing_session)
    await _set_clock(timing_session, recorder.WINDOW_END)
    await timing_session.execute(
        text(f"""
        INSERT INTO {COVERAGE} (market, covered_from, covered_until, completed_at)
        VALUES ('KRW-BTC', :opened, :end, :end)
    """),
        {"opened": recorder.WINDOW_END - BAR, "end": recorder.WINDOW_END},
    )
    await recorder.run_once(timing_session, markets=[MARKET], commit=True)
    assert (
        await timing_session.execute(text(f"SELECT count(*) FROM {BARS}"))
    ).scalar_one() == 0


async def test_receipt_functions_own_runtime_timing_writes(timing_session):
    roles = (
        await timing_session.execute(
            text("""
        SELECT p.proname, p.prosecdef, acl.grantee
        FROM pg_proc AS p
        JOIN pg_namespace AS n ON p.pronamespace = n.oid
        CROSS JOIN LATERAL aclexplode(p.proacl) AS acl
        WHERE n.nspname = 'research'
          AND p.proname IN ('activate_upbit_squeeze', 'close_upbit_squeeze', 'admit_upbit_squeeze')
    """)
        )
    ).all()
    assert {row.proname for row in roles} == {
        "activate_upbit_squeeze",
        "close_upbit_squeeze",
        "admit_upbit_squeeze",
    }
    assert all(row.prosecdef and row.grantee != 0 for row in roles)
    writes = (
        await timing_session.execute(
            text("""
        SELECT c.relname, acl.privilege_type
        FROM pg_class AS c
        JOIN pg_namespace AS n ON c.relnamespace = n.oid
        CROSS JOIN LATERAL aclexplode(c.relacl) AS acl
        JOIN pg_roles AS role ON acl.grantee = role.oid
        WHERE n.nspname = 'research' AND role.rolname = 'at_app'
          AND c.relname IN ('upbit_squeeze_shadow_activation', 'upbit_squeeze_shadow_closure',
                            'upbit_squeeze_shadow_admissions')
          AND acl.privilege_type IN ('INSERT', 'UPDATE', 'DELETE', 'TRUNCATE')
    """)
        )
    ).all()
    assert writes == []
