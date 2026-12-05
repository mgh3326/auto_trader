"""CI-only: the add-on retro reads against the PostgreSQL schema (hk 8495)."""

from datetime import timedelta
from decimal import Decimal

import pytest

from app.models.crypto_candles import CryptoCandle1m
from app.models.crypto_instruments import CryptoInstrument
from app.models.execution_ledger import ExecutionLedger
from app.schemas.execution_ledger import ExecutionLedgerUpsert
from app.services.upbit_addon_arm_retro import reader, report, rules
from tests.services.execution_ledger._quarantine_fixtures import row_kwargs

from ._series import T0, at, plan
from .test_report import EXAMPLE

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

#: A market no other test seeds.
MARKET = "KRW-HK8495"


async def _instrument(session) -> int:
    row = CryptoInstrument(
        venue="upbit",
        product="spot",
        venue_symbol=MARKET,
        base_asset="HK8495",
        quote_asset="KRW",
    )
    session.add(row)
    await session.flush()
    return row.id


def _candle(instrument_id: int, minute: int, price: int, received, low=None):
    return CryptoCandle1m(
        instrument_id=instrument_id,
        time=at(minute),
        open=price,
        high=price,
        low=price if low is None else low,
        close=price,
        base_volume=1,
        source="test",
        source_event_at=received,
        # The collector's insert time can precede its page receipt.
        ingested_at=at(minute + 1),
    )


async def test_a_bar_received_after_its_decision_is_not_used(db_session):
    try:
        instrument_id = await _instrument(db_session)
        prompt = at(0) + timedelta(seconds=125)
        late = at(1) + timedelta(hours=2)
        db_session.add_all(
            [
                _candle(instrument_id, 0, 79000, at(1) + timedelta(seconds=65)),
                # Touches the zone, but its page arrived two hours later.
                _candle(instrument_id, 1, 79000, late, low=78000),
                # Received after the evaluation instant: not even read.
                _candle(instrument_id, 2, 79000, at(10000)),
                _candle(instrument_id, 3, 79000, prompt + timedelta(minutes=3)),
            ]
        )
        await db_session.flush()

        bars = await reader.read_bars(
            db_session,
            [MARKET],
            start=T0,
            end=at(10),
            evaluated_at=at(1000),
        )

        stored = bars[MARKET]
        assert sorted(stored) == [at(0), at(1), at(3)]
        assert stored[at(1)].received_at == late
        view = rules.Window(T0, T0, at(10), at(1000), timedelta(seconds=180))
        result = rules.price_touch(plan(MARKET), stored, view)
        assert (result.outcome, result.event_minute) == ("data_missing", at(1))
    finally:
        await db_session.rollback()


async def test_real_fills_are_in_effect_upbit_live_rows_in_the_window(db_session):
    def row(order: str, **changes):
        values = row_kwargs(
            symbol="HK8495",
            order_no=order,
            broker="upbit",
            venue="upbit_krw",
            instrument_type="crypto",
            source="reconciler",
            raw_payload_json=None,
            filled_qty="2",
            filled_price="78000",
            filled_notional="156000",
            currency="KRW",
            filled_at=at(5).isoformat(),
        )
        return ExecutionLedger(
            **ExecutionLedgerUpsert(**(values | changes)).model_dump()
        )

    try:
        db_session.add_all(
            [
                row("hk8495-1"),
                # The websocket copy of the same order is not listed twice.
                row("hk8495-1", source="websocket", fill_seq=9),
                row("hk8495-2", filled_at=at(500).isoformat()),
                row("hk8495-3", account_mode="mock"),
                row("SEED-hk8495", source="manual_import"),
            ]
        )
        await db_session.flush()

        fills = await reader.read_real_fills(db_session, [MARKET], start=T0, end=at(60))

        assert [(f.symbol, f.quantity, f.source) for f in fills] == [
            (MARKET, Decimal("2"), "reconciler")
        ]
    finally:
        await db_session.rollback()


async def test_the_whole_report_reads_inside_the_read_only_snapshot(db_session):
    loaded = report.Conditions.model_validate_json(EXAMPLE.read_text("utf-8"))
    view = loaded.window(
        loaded.decided_at, loaded.decided_at + timedelta(hours=1), at(100000)
    )

    result = await report.read_report(db_session, loaded, view)

    assert [coin["symbol"] for coin in result["coins"]] == list(report.SYMBOLS)
    assert result["real_fills"]["state"] in {"none", "present"}
    assert not db_session.in_transaction()
