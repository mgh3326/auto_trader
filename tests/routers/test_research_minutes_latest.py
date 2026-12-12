"""Exercise the token gate and the shared read-through through HTTP."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pandas as pd
import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.main import app
from app.mcp_server.tooling import market_data_quotes
from app.routers import research_minutes_latest as latest
from app.services.research_candles import minute_read_through
from tests.services.research_candles.test_minute_read_through import (
    MINUTE,
    OPEN,
    frame_for,
)
from tests.services.research_candles.test_minute_read_through import (
    dependencies as dependencies,
)

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]
HEADER = "X-Research-Minutes-Ingest-Token"
TOKEN = "test-machine-token"
PATH = "/trading/api/research-minutes/latest"


@pytest.fixture
def http_read(dependencies, monkeypatch):
    db, redis, candle_client = dependencies
    observed = OPEN + 3 * MINUTE + timedelta(seconds=11)
    monkeypatch.setattr(latest, "datetime", Mock(now=Mock(return_value=observed)))
    monkeypatch.setattr(
        latest, "AsyncSessionLocal", minute_read_through.AsyncSessionLocal
    )
    monkeypatch.setattr(settings, "RESEARCH_MINUTES_INGEST_TOKEN", TOKEN)
    monkeypatch.setattr(settings, "RESEARCH_MINUTES_INGEST_TOKEN_HEADER", HEADER)
    monkeypatch.setattr(settings, "SESSION_MINUTES_BUDGET_ON_DEMAND", 5)
    quote_client = AsyncMock()
    quote_client.inquire_minute_chart.return_value = frame_for(2, 3)
    monkeypatch.setattr(
        market_data_quotes, "KISClient", Mock(return_value=quote_client)
    )

    async def read(*, authorized=True, root_path="", **params):
        query = {
            "market": "kr",
            "symbol": "005930",
            "venue": "KRX",
            "session": "KRX_REGULAR",
            "minutes": 3,
        }
        query.update(params)
        async with AsyncClient(
            transport=ASGITransport(app=app, root_path=root_path),
            base_url="https://test",
        ) as client:
            client.cookies.set("session", "session-cookie")
            return await client.get(
                root_path + PATH,
                params=query,
                headers={HEADER: TOKEN} if authorized else {},
            )

    return read, db, redis, candle_client, quote_client


async def test_stored_complete(http_read):
    read, db, redis, candles, quote = http_read
    for offset in range(3):
        db.seed(offset)
        db.seed(offset, venue="NTX", session="NXT_OVERLAP", price=99)
    response = await read()
    assert response.status_code == 200
    body = response.json()
    minutes = body["minute_read"]
    assert (minutes["status"], minutes["state"], minutes["provider_calls"]) == (
        "ok",
        "complete",
        0,
    )
    assert [bar["close"] for bar in minutes["bars"]] == ["10"] * 3
    assert minutes["bars"][0]["first_received_at"] == "2026-12-02T10:00:00Z"
    assert body["quote"]["market_time"] == "2026-12-02T00:03:00Z"
    assert body["quote"]["status"] == "ok"
    assert body["provider_calls"] == 1
    candles.inquire_minute_chart.assert_not_awaited()
    quote.inquire_minute_chart.assert_awaited_once_with(
        code="005930", market="J", time_unit=1, n=30
    )
    assert db.commits == 0 and not redis.records


async def test_cache_batch_has_no_first_receipt(http_read):
    read, db, _, _, _ = http_read
    for offset in range(3):
        db.seed(offset)
    db.rows[OPEN, "005930", "KRX"]["batch_id"] = "backfill-legacy-minute-test"
    response = await read()
    assert response.status_code == 200
    bars = response.json()["minute_read"]["bars"]
    assert bars[0]["first_received_at"] is None
    assert bars[1]["first_received_at"] == "2026-12-02T10:00:00Z"


async def test_current_minute_is_pending_without_request_or_provider_call(
    http_read, monkeypatch
):
    read, db, redis, candles, _ = http_read
    observed = OPEN + 14 * MINUTE + timedelta(seconds=11)
    monkeypatch.setattr(latest, "datetime", Mock(now=Mock(return_value=observed)))
    monkeypatch.setattr(minute_read_through, "RUN_CADENCE", timedelta(minutes=5))
    for offset in range(11, 14):
        db.seed(offset)

    minutes = (await read()).json()["minute_read"]

    assert (minutes["status"], minutes["state"], minutes["missing_minutes"]) == (
        "ok",
        "complete",
        0,
    )
    assert minutes["pending_minutes"] == 6
    assert len(minutes["bars"]) == 3
    assert minutes["provider_calls"] == 0
    assert not redis.records
    candles.inquire_minute_chart.assert_not_awaited()


async def test_minute_becomes_due_at_close_plus_ten_seconds(http_read, monkeypatch):
    read, db, redis, candles, _ = http_read
    observed = OPEN + 4 * MINUTE + timedelta(seconds=10)
    monkeypatch.setattr(latest, "datetime", Mock(now=Mock(return_value=observed)))
    monkeypatch.setattr(minute_read_through, "RUN_CADENCE", timedelta(minutes=1))
    db.seed(1)
    db.seed(2)
    candles.inquire_minute_chart.return_value = pd.DataFrame()

    minutes = (await read()).json()["minute_read"]

    assert minutes["status"] == "ok"
    assert minutes["missing_minutes"] == 0
    assert minutes["pending_minutes"] == 2
    assert not minutes["request_id"]
    assert minutes["provider_calls"] == 0
    assert not redis.records
    candles.inquire_minute_chart.assert_not_awaited()

    observed = OPEN + 5 * MINUTE + timedelta(seconds=10)
    monkeypatch.setattr(latest, "datetime", Mock(now=Mock(return_value=observed)))
    candles.inquire_minute_chart.return_value = pd.DataFrame()
    minutes = (await read()).json()["minute_read"]
    assert minutes["status"] == "partial"
    assert minutes["missing_minutes"] == 1
    assert minutes["request_id"]
    assert minutes["provider_calls"] == 1
    assert len(redis.records) == 1
    candles.inquire_minute_chart.assert_awaited_once()


async def test_old_real_gap_still_queues_and_reads_provider(http_read, monkeypatch):
    read, db, redis, candles, _ = http_read
    observed = OPEN + 12 * MINUTE + timedelta(seconds=11)
    monkeypatch.setattr(latest, "datetime", Mock(now=Mock(return_value=observed)))
    monkeypatch.setattr(minute_read_through, "RUN_CADENCE", timedelta(minutes=5))
    for offset in range(1, 12):
        db.seed(offset)
    candles.inquire_minute_chart.return_value = pd.DataFrame()

    minutes = (await read(minutes=12)).json()["minute_read"]

    assert (minutes["status"], minutes["state"], minutes["missing_minutes"]) == (
        "partial",
        "partial",
        1,
    )
    assert minutes["pending_minutes"] == 4
    assert minutes["request_id"]
    assert minutes["provider_calls"] == 1
    assert len(redis.records) == 1
    candles.inquire_minute_chart.assert_awaited_once()


async def test_one_page_fills_only_closed_same_session_bars(http_read):
    read, db, redis, candles, _ = http_read
    db.seed(0)
    candles.inquire_minute_chart.return_value = frame_for(0, 1, 2)
    body = (await read()).json()
    minutes = body["minute_read"]
    assert (minutes["state"], minutes["provider_calls"], body["provider_calls"]) == (
        "complete",
        1,
        2,
    )
    assert [bar["close"] for bar in minutes["bars"]] == ["10", "20", "20"]
    assert len(db.rows) == 3
    assert db.commits == 1
    request_id = minutes["request_id"]
    assert request_id and list(redis.records) == [
        "research:minute-request:v1:kr:005930:KRX:KRX_REGULAR"
    ]
    inserted = [
        row for row in db.rows.values() if row["batch_id"].startswith("ondemand-")
    ]
    assert len(inserted) == 2
    assert all(
        row["batch_id"].startswith(f"ondemand-{request_id}-") for row in inserted
    )


async def test_010120_empty_cache_page_still_queues_session_backfill(http_read):
    read, db, redis, candles, _ = http_read
    candles.inquire_minute_chart.return_value = frame_for(0, 1, 2)

    body = (await read(symbol="010120")).json()
    minutes = body["minute_read"]

    assert minutes["state"] == "complete"
    assert minutes["request_state"] == "queued"
    assert minutes["request_id"]
    assert len(db.rows) == 3
    assert list(redis.records) == [
        "research:minute-request:v1:kr:010120:KRX:KRX_REGULAR"
    ]
    batch_ids = {row["batch_id"] for row in db.rows.values()}
    assert len(batch_ids) == 1
    assert next(iter(batch_ids)).startswith(f"ondemand-{minutes['request_id']}-")
    assert candles.inquire_minute_chart.await_count == 1


async def test_duplicate_latest_open_reuses_request_without_another_minute_call(
    http_read,
):
    read, _, redis, candles, _ = http_read
    candles.inquire_minute_chart.return_value = frame_for(0, 1, 2)

    first = (await read(symbol="010120")).json()["minute_read"]
    second = (await read(symbol="010120")).json()["minute_read"]

    assert first["request_id"] == second["request_id"]
    assert second["request_state"] == "queued"
    assert candles.inquire_minute_chart.await_count == 1
    assert list(redis.records) == [
        "research:minute-request:v1:kr:010120:KRX:KRX_REGULAR"
    ]


async def test_partial_keeps_bars_and_returns_the_existing_request(http_read):
    read, db, redis, candles, _ = http_read
    db.seed(0)
    candles.inquire_minute_chart.return_value = frame_for(2)
    minutes = (await read()).json()["minute_read"]
    assert (minutes["status"], minutes["state"], minutes["request_state"]) == (
        "partial",
        "partial",
        "queued",
    )
    assert minutes["missing_minutes"] == 1
    assert minutes["remaining_start"] == "2026-12-02T00:01:00Z"
    assert minutes["remaining_end"] == "2026-12-02T00:02:00Z"
    assert list(redis.records) == [
        "research:minute-request:v1:kr:005930:KRX:KRX_REGULAR"
    ]


@pytest.mark.parametrize(
    "params,status",
    [
        ({"venue": "NXT", "session": "NXT_POST"}, "session_closed"),
        ({"venue": "TOSS_INTEGRATED"}, "unsupported"),
        ({"market": "us", "venue": "NASD", "session": "US_DAY"}, "unsupported"),
    ],
)
async def test_closed_or_unsupported_never_reads(
    http_read, monkeypatch, params, status
):
    read, _, _, _, _ = http_read
    session = Mock(side_effect=AssertionError("DB must not be used"))
    monkeypatch.setattr(latest, "AsyncSessionLocal", session)
    body = (await read(**params)).json()
    assert body["quote"]["status"] == body["minute_read"]["status"] == status
    assert body["provider_calls"] == 0
    session.assert_not_called()


async def test_provider_errors_are_class_only_and_preserve_stored_bars(http_read):
    read, db, redis, candles, quote = http_read
    db.seed(0)
    candles.inquire_minute_chart.side_effect = TimeoutError("provider secret")
    quote.inquire_minute_chart.side_effect = ConnectionError("quote secret")
    response = await read()
    body = response.json()
    assert "secret" not in response.text
    assert body["quote"]["status"] == body["minute_read"]["status"] == "provider_error"
    assert body["quote"]["error_class"] == "ConnectionError"
    assert body["minute_read"]["error_class"] == "TimeoutError"
    assert len(body["minute_read"]["bars"]) == 1
    assert body["minute_read"]["request_state"] == "queued"
    assert body["minute_read"]["request_id"]
    assert len(redis.records) == 1
    assert '"state":"queued"' in next(iter(redis.records.values()))
    assert body["provider_calls"] == 2


@pytest.mark.parametrize(
    "enabled,token,code", [(False, TOKEN, 404), (True, "", 403), (True, TOKEN, 401)]
)
async def test_machine_auth_refuses_before_any_read(
    http_read, monkeypatch, enabled, token, code
):
    read, _, _, candles, quote = http_read
    monkeypatch.setattr(settings, "RESEARCH_MINUTES_INGEST_ENABLED", enabled)
    monkeypatch.setattr(settings, "RESEARCH_MINUTES_INGEST_TOKEN", token)
    session = Mock(side_effect=AssertionError("DB must not be used"))
    monkeypatch.setattr(latest, "AsyncSessionLocal", session)
    assert (await read(authorized=False)).status_code == code
    session.assert_not_called()
    candles.inquire_minute_chart.assert_not_awaited()
    quote.inquire_minute_chart.assert_not_awaited()


@pytest.mark.parametrize(
    "quote_at,status",
    [("10:00:00", "ok"), ("08:00:00", "partial"), (None, "confirmed_no_data")],
)
async def test_us_quote_requires_exact_exchange_and_session(
    http_read, monkeypatch, quote_at, status
):
    read, db, _, candles, quote = http_read
    db.market = "us"
    observed = datetime(2026, 12, 2, 15, 3, tzinfo=UTC)
    monkeypatch.setattr(latest, "datetime", Mock(now=Mock(return_value=observed)))
    candles.inquire_overseas_minute_chart.return_value = Mock(frame=pd.DataFrame())
    quote.inquire_overseas_price.return_value = (
        pd.DataFrame([{"close": 100, "quote_asof": f"2026-12-02T{quote_at}-05:00"}])
        if quote_at
        else pd.DataFrame()
    )
    body = (
        await read(market="us", symbol="AAPL", venue="NASD", session="US_REGULAR")
    ).json()
    assert body["quote"]["status"] == status
    assert body["quote"]["price"] == ("100.0" if status == "ok" else None)
    quote.inquire_overseas_price.assert_awaited_once_with("AAPL", "NASD")
    assert body["minute_read"]["status"] == "partial"


async def test_timestamp_less_us_price_uses_timestamped_trade(http_read, monkeypatch):
    read, db, _, candles, quote = http_read
    db.market = "us"
    observed = datetime(2026, 12, 2, 13, 3, tzinfo=UTC)
    monkeypatch.setattr(latest, "datetime", Mock(now=Mock(return_value=observed)))
    candles.inquire_overseas_minute_chart.return_value = Mock(frame=pd.DataFrame())
    quote.inquire_overseas_price.return_value = pd.DataFrame(
        [{"close": 333.0035, "previous_close": 333.26, "quote_asof": None}]
    )
    frame = pd.DataFrame(
        [
            {"datetime": "2026-12-01 19:59", "close": 300, "volume": 1},
            {"datetime": "2026-12-02 08:02", "close": 333, "volume": 1},
            {"datetime": "2026-12-02 08:03", "close": 334, "volume": 0},
        ]
    )
    quote.inquire_overseas_minute_chart.return_value = Mock(frame=frame)
    body = (
        await read(market="us", symbol="AAPL", venue="NASD", session="US_PRE")
    ).json()
    assert body["quote"]["status"] == "ok"
    assert body["quote"]["price"] == "333.0"
    assert body["quote"]["source"] == "kis_overseas_minute_last_trade"
    assert body["quote"]["market_time"] == "2026-12-02T13:02:00Z"
    assert body["quote"]["provider_calls"] == 2
    assert body["provider_calls"] == 3
    quote.inquire_overseas_minute_chart.assert_awaited_once_with(
        "AAPL", exchange_code="NASD", n=30
    )


async def test_csat_regular_session_uses_adjusted_bounds(http_read, monkeypatch):
    read, db, redis, candles, quote = http_read
    clock = Mock(return_value=datetime(2026, 11, 19, 0, 30, tzinfo=UTC))
    monkeypatch.setattr(latest, "datetime", Mock(now=clock))
    before = (await read()).json()
    assert before["minute_read"]["status"] == "session_closed"
    assert before["provider_calls"] == 0
    assert not redis.records
    clock.return_value = datetime(2026, 11, 19, 7, 10, 11, tzinfo=UTC)
    frame = frame_for(0)
    frame["datetime"] = pd.Timestamp("2026-11-19 16:09")
    candles.inquire_minute_chart.return_value = frame
    quote.inquire_minute_chart.return_value = frame
    after = (await read(minutes=1)).json()
    assert after["minute_read"]["request_id"] is None
    assert after["minute_read"]["pending_minutes"] == 2
    assert after["quote"]["status"] == "ok"
    assert after["minute_read"]["status"] == "ok"
    assert after["minute_read"]["bars"] == []
    candles.inquire_minute_chart.assert_not_awaited()
    assert not db.rows and not redis.records
    still_regular = (await read(minutes=1, session="KRX_AFTER")).json()
    assert still_regular["minute_read"]["status"] == "session_closed"
    assert still_regular["provider_calls"] == 0
    assert not redis.records


@pytest.mark.parametrize("stored_count", [1, 3])
async def test_p2_active_suppresses_quotes_and_minute_pages(
    http_read, monkeypatch, stored_count
):
    read, db, _, candles, quote = http_read
    for offset in range(stored_count):
        db.seed(offset)
    monkeypatch.setattr(
        minute_read_through.kis_p2_active, "pilot_active", AsyncMock(return_value=True)
    )
    body = (await read()).json()
    assert body["provider_calls"] == 0
    assert body["quote"]["status"] == "partial"
    assert len(body["minute_read"]["bars"]) == stored_count
    candles.inquire_minute_chart.assert_not_awaited()
    quote.inquire_minute_chart.assert_not_awaited()


@pytest.mark.parametrize(
    "enabled,token,authorized,expected",
    [(False, TOKEN, True, 404), (True, "", False, 403), (True, TOKEN, False, 401)],
)
async def test_mounted_latest_retains_machine_gate(
    http_read, monkeypatch, enabled, token, authorized, expected
):
    read, _, _, candles, quote = http_read
    monkeypatch.setattr(settings, "RESEARCH_MINUTES_INGEST_ENABLED", enabled)
    monkeypatch.setattr(settings, "RESEARCH_MINUTES_INGEST_TOKEN", token)
    # Closed session needs no DB reads even if authorization runs incorrectly.
    response = await read(
        authorized=authorized, root_path="/portfolio", session="KRX_AFTER"
    )
    assert response.status_code == expected
    candles.inquire_minute_chart.assert_not_awaited()
    quote.inquire_minute_chart.assert_not_awaited()


async def test_mounted_latest_accepts_the_machine_token(http_read):
    read, _, _, _, _ = http_read
    response = await read(root_path="/prefix", session="KRX_AFTER")
    assert response.status_code == 200
    assert response.json()["quote"]["status"] == "session_closed"
