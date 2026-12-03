"""retro/v1 ``get_bars`` crypto 1m first receipt (hk 6701 ``source_event_at``).

A stored crypto 1m bar states its page receipt as ``first_received_at``. A bar
whose receipt is unknown carries no such key and says ``unavailable``. Daily
crypto bars and every other market keep their output unchanged.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from app.services.fillwire_chart import client as fillwire
from app.services.retro_v1 import read_get_bars
from tests.services.retro_v1.support import FakeSession, bar_row, validate

pytestmark = pytest.mark.unit

DAY = date(2026, 11, 25)
OPEN_AT = datetime(2026, 11, 25, 0, 0, tzinfo=UTC)
RECEIVED = OPEN_AT + timedelta(minutes=1, seconds=3)


def crypto_minute(at: datetime = OPEN_AT, **kw: object) -> dict[str, object]:
    return bar_row("KRW-BTC", at, "95000000", venue="upbit", source="upbit_ws", **kw)


async def read_crypto_minutes(rows: list[object]) -> dict[str, object]:
    session = FakeSession({"FROM public.crypto_candles_1m": rows})
    response = await read_get_bars(
        session, symbol="KRW-BTC", market="crypto", tf="1m", from_=DAY, to=DAY
    )
    validate(response, "GetBarsResponse")
    return response


@pytest.mark.asyncio
async def test_stored_page_receipt_is_the_first_received_at() -> None:
    response = await read_crypto_minutes([crypto_minute(source_event_at=RECEIVED)])

    row = response["data"][0]
    assert row["first_received_at"] == "2026-11-25T00:01:03Z"
    assert "first_received_reason" not in row
    assert not [u for u in response["unknowns"] if u["field"] == "data"]


@pytest.mark.asyncio
async def test_missing_receipt_has_no_key_and_says_unavailable() -> None:
    response = await read_crypto_minutes([crypto_minute(source_event_at=None)])

    row = response["data"][0]
    assert "first_received_at" not in row
    assert row["first_received_reason"] == "unavailable"


@pytest.mark.asyncio
async def test_receipt_without_a_zone_is_not_an_instant_so_unavailable() -> None:
    naive = RECEIVED.replace(tzinfo=None)
    response = await read_crypto_minutes([crypto_minute(source_event_at=naive)])

    row = response["data"][0]
    assert "first_received_at" not in row
    assert row["first_received_reason"] == "unavailable"


@pytest.mark.asyncio
async def test_each_bar_states_its_own_receipt() -> None:
    later = OPEN_AT + timedelta(minutes=1)
    response = await read_crypto_minutes(
        [
            crypto_minute(OPEN_AT, source_event_at=RECEIVED),
            crypto_minute(later, source_event_at=None),
        ]
    )

    first, second = response["data"]
    assert first["first_received_at"] == "2026-11-25T00:01:03Z"
    assert "first_received_reason" not in first
    assert "first_received_at" not in second
    assert second["first_received_reason"] == "unavailable"


@pytest.mark.asyncio
async def test_daily_crypto_rows_carry_no_receipt_fields() -> None:
    session = FakeSession(
        {"FROM public.crypto_candles_1d": [bar_row("KRW-BTC", OPEN_AT, "95000000")]}
    )
    response = await read_get_bars(
        session, symbol="KRW-BTC", market="crypto", tf="1d", from_=DAY, to=DAY
    )

    validate(response, "GetBarsResponse")
    row = response["data"][0]
    assert not {"first_received_at", "first_received_reason"} & set(row)


@pytest.mark.asyncio
async def test_fillwire_served_crypto_minute_says_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    served = fillwire.FillwireBar(
        time=OPEN_AT,
        open=Decimal("95000000"),
        high=Decimal("95000000"),
        low=Decimal("95000000"),
        close=Decimal("95000000"),
        volume=Decimal("1"),
        source="FILLWIRE",
        venue="upbit",
    )
    monkeypatch.setattr(fillwire, "fillwire_chart_enabled", lambda cfg=None: True)
    monkeypatch.setattr(fillwire, "fetch_bars", AsyncMock(return_value=[served]))

    response = await read_get_bars(
        FakeSession({}), symbol="KRW-BTC", market="crypto", tf="1m", from_=DAY, to=DAY
    )

    validate(response, "GetBarsResponse")
    row = response["data"][0]
    assert row["source"] == "FILLWIRE"
    assert "first_received_at" not in row
    assert row["first_received_reason"] == "unavailable"
