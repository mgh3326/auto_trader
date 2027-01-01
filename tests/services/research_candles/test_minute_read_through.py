from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pandas as pd
import pytest

from app.mcp_server.tooling.market_data_quotes import _get_ohlcv_impl
from app.routers.invest_api import get_stock_detail_candles
from app.services.research_candles import minute_read_through as reader

OPEN = datetime(2026, 12, 2, 0, tzinfo=UTC)
MINUTE = timedelta(minutes=1)


class MemorySession:
    """Exercise the production SQL writer and its conflict key without a DB."""

    def __init__(self):
        self.rows = {}
        self.commits = 0
        self.market = "kr"

    def seed(self, offset, *, venue="KRX", session="KRX_REGULAR", price=10):
        time_utc = OPEN + offset * MINUTE
        self.rows[time_utc, "005930", venue] = {
            "time_utc": time_utc,
            "symbol": "005930",
            "venue": venue,
            "session_segment": session,
            "open": price,
            "high": price,
            "low": price,
            "close": price,
            "volume": 1,
            "value": price,
            "source": "KIS",
            "batch_id": "test-live",
            "retrieved_at": OPEN + timedelta(hours=10),
        }

    async def execute(self, statement, params):
        sql = str(statement).strip()
        assert f"public.{self.market}_candles_1m" in sql
        partition = "venue" if self.market == "kr" else "exchange"
        if sql.startswith("INSERT"):
            assert f"ON CONFLICT (time, symbol, {partition}) DO UPDATE SET" in sql
            key = (params["time_utc"], params["symbol"], params["venue"])
            if key in self.rows:
                return SimpleNamespace(rowcount=0)
            self.rows[key] = params
            return SimpleNamespace(rowcount=1)

        if sql.startswith("SELECT time, symbol"):
            # The writer's skip read: stored rows whose upsert with this batch
            # would leave them unchanged (mirrors _receipt_rewrites in SQL).
            incoming = params["batch_id"].lower()
            weak_incoming = "backfill" in incoming or incoming.startswith("promote-")
            skipped = [
                (row["time_utc"], row["symbol"], row["venue"])
                for row in self.rows.values()
                if row["batch_id"] is not None
                and row["symbol"] in params["symbols"]
                and params["time_from"] <= row["time_utc"] <= params["time_to"]
                and not (
                    (
                        "backfill" in row["batch_id"].lower()
                        or row["batch_id"].lower().startswith("promote-")
                    )
                    and not weak_incoming
                )
            ]
            return SimpleNamespace(all=lambda: skipped)

        assert f"{partition} = :venue" in sql and "session_segment = :segment" in sql
        selected = [
            row
            for _, row in sorted(self.rows.items())
            if row["symbol"] == params["symbol"]
            and row["venue"] == params["venue"]
            and (
                row["session_segment"] == params["segment"]
                or (
                    params.get("legacy_nxt")
                    and row["session_segment"] == "UNKNOWN"
                    and row["source"] == "KIS"
                    and params["legacy_start"] <= row["time_utc"] < params["legacy_end"]
                )
            )
            and params["start"] <= row["time_utc"] < params["end"]
        ]
        return SimpleNamespace(mappings=lambda: selected)

    async def scalar(self, statement, params):
        return "NASD" if self.market == "us" else True

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        pass


class MemoryRedis:
    def __init__(self):
        self.records = {}

    async def get(self, key):
        return self.records.get(key)

    async def set(self, key, value, *, nx, ex):
        assert nx and ex == 3600
        if key in self.records:
            return False
        self.records[key] = value
        return True


@pytest.fixture
def dependencies(monkeypatch):
    from app.core.config import settings
    from app.services import kis_p2_active

    monkeypatch.setattr(settings, "RESEARCH_MINUTES_INGEST_ENABLED", True)
    monkeypatch.setattr(kis_p2_active, "pilot_active", AsyncMock(return_value=False))
    # Most read-through tests model a collector that has had a chance to run
    # each minute; cadence lag has dedicated five-minute cases in the router tests.
    monkeypatch.setattr(reader, "RUN_CADENCE", timedelta(minutes=1))
    db, redis = MemorySession(), MemoryRedis()

    @asynccontextmanager
    async def open_db():
        yield db

    @asynccontextmanager
    async def open_redis():
        yield redis

    kis = AsyncMock()
    monkeypatch.setattr(reader, "AsyncSessionLocal", open_db)
    monkeypatch.setattr(reader.requests, "redis_client", open_redis)
    monkeypatch.setattr(reader, "KISClient", Mock(return_value=kis))
    return db, redis, kis


def frame_for(*offsets):
    return pd.DataFrame(
        [
            {
                "datetime": pd.Timestamp("2026-12-02 09:00") + offset * MINUTE,
                "open": 20,
                "high": 20,
                "low": 20,
                "close": 20,
                "volume": 1,
                "value": (offset + 1) * 20,
            }
            for offset in offsets
        ]
    )


@pytest.mark.asyncio
async def test_full_range_uses_only_requested_venue_and_session(dependencies):
    db, redis, kis = dependencies
    db.seed(0)
    db.seed(1)
    db.seed(0, venue="NTX", session="NXT_OVERLAP", price=99)
    db.seed(1, venue="NTX", session="NXT_OVERLAP", price=99)
    kwargs = {
        "market": "kr",
        "symbol": "005930",
        "period": "1m",
        "count": 2,
        "now": OPEN + 2 * MINUTE + timedelta(seconds=11),
    }

    krx = await reader.read_minute_chart(**kwargs)
    nxt = await reader.read_minute_chart(**kwargs, venue="NTX")

    assert krx.status.state == nxt.status.state == "complete"
    assert krx.frame["close"].tolist() == [10, 10]
    assert nxt.frame["close"].tolist() == [99, 99]
    assert nxt.frame["venues"].tolist() == [["NTX"], ["NTX"]]
    kis.inquire_minute_chart.assert_not_awaited()
    assert not redis.records


@pytest.mark.asyncio
async def test_small_gap_writes_closed_bars_once_and_reuses_first_receipt(dependencies):
    db, redis, kis = dependencies
    db.seed(0)
    db.seed(1, venue="NTX", session="NXT_OVERLAP", price=99)
    kis.inquire_minute_chart.return_value = frame_for(0, 1, 2)
    kwargs = {
        "market": "kr",
        "symbol": "005930",
        "period": "1m",
        "count": 2,
        "now": OPEN + 2 * MINUTE + timedelta(seconds=11),
    }

    first = await reader.read_minute_chart(**kwargs)
    receipt = db.rows[OPEN + MINUTE, "005930", "KRX"]["retrieved_at"]
    second = await reader.read_minute_chart(**kwargs)

    kis.inquire_minute_chart.assert_awaited_once_with(
        "005930", market="J", time_unit=1, n=200, end_time="090100"
    )
    assert first.status.state == "accepted"
    assert second.status.state == "accepted"
    assert first.frame["close"].tolist() == second.frame["close"].tolist() == [10, 20]
    assert (OPEN + 2 * MINUTE, "005930", "KRX") not in db.rows
    assert db.rows[OPEN + MINUTE, "005930", "KRX"]["retrieved_at"] == receipt
    assert db.commits == 1
    request_id = first.status.request_id
    assert request_id and len(redis.records) == 1
    assert db.rows[OPEN + MINUTE, "005930", "KRX"]["batch_id"].startswith(
        f"ondemand-{request_id}-"
    )


@pytest.mark.asyncio
async def test_large_gap_exposes_same_coalesced_request_and_partial_rows_on_both_surfaces(
    dependencies, monkeypatch
):
    db, redis, kis = dependencies
    db.seed(0)
    real_read = reader.read_minute_chart

    async def read_at_fixed_time(**kwargs):
        return await real_read(**kwargs, now=OPEN + timedelta(hours=4, seconds=11))

    monkeypatch.setattr(reader, "read_minute_chart", read_at_fixed_time)
    mcp = await _get_ohlcv_impl("005930", market="kr", period="5m", count=200)
    web = await get_stock_detail_candles(
        "kr", "005930", object(), period="5m", venue=None
    )

    assert mcp["minute_read"] == web.minute_read.model_dump(mode="json")
    status = web.minute_read
    assert status.state == "accepted"
    assert status.missing_minutes == 239
    assert mcp["rows"][0]["close"] == web.candles[0].close == 10
    key = reader.requests.RequestKey.model_validate(status.key)
    assert list(redis.records) == [key.storage_key]
    kis.inquire_minute_chart.assert_not_awaited()

    record = reader.requests.RequestRecord.model_validate_json(
        redis.records[key.storage_key]
    )
    redis.records[key.storage_key] = record.model_copy(
        update={"state": "collecting"}
    ).model_dump_json()
    running = await get_stock_detail_candles(
        "kr", "005930", object(), period="5m", venue=None
    )
    assert running.minute_read.state == "running"
    assert running.minute_read.request_id == record.request_id


@pytest.mark.asyncio
async def test_us_historical_small_gap_uses_one_exchange_page_and_persists(
    dependencies, monkeypatch
):
    db, redis, kis = dependencies
    db.market = "us"
    monkeypatch.setattr(
        reader, "get_us_exchange_by_symbol", AsyncMock(return_value="NASD")
    )
    kis.inquire_overseas_minute_chart.return_value = SimpleNamespace(
        frame=pd.DataFrame(
            [
                {
                    "datetime": pd.Timestamp("2026-12-01 09:30"),
                    "open": 20,
                    "high": 20,
                    "low": 20,
                    "close": 20,
                    "volume": 1,
                    "value": 20,
                }
            ]
        )
    )
    result = await reader.read_minute_chart(
        market="us",
        symbol="AAPL",
        period="1m",
        count=1,
        cutoff=datetime(2026, 12, 1, 9, 30),
        now=datetime(2026, 12, 2, 16, tzinfo=UTC),
    )

    kis.inquire_overseas_minute_chart.assert_awaited_once_with(
        "AAPL", exchange_code="NASD", n=120, keyb="20261201093000"
    )
    assert result.status.state == "complete"
    assert result.frame["close"].tolist() == [20]
    assert list(db.rows) == [
        (datetime(2026, 12, 1, 14, 30, tzinfo=UTC), "AAPL", "NASD")
    ]
    assert not redis.records


@pytest.mark.asyncio
async def test_dated_kr_page_uses_history_and_marks_backfill(dependencies):
    from app.core.market_data_receipt import is_first_receipt_batch

    db, _, kis = dependencies
    kis.inquire_time_dailychartprice.return_value = frame_for(0)
    result = await reader.read_minute_chart(
        market="kr",
        symbol="005930",
        period="1m",
        count=1,
        now=OPEN + timedelta(days=1),
        cutoff=OPEN,
    )
    kis.inquire_time_dailychartprice.assert_awaited_once_with(
        "005930",
        market="J",
        n=200,
        end_date=pd.Timestamp("2026-12-02"),
        end_time="090000",
    )
    kis.inquire_minute_chart.assert_not_awaited()
    assert result.status.state == "complete"
    assert not is_first_receipt_batch(db.rows[OPEN, "005930", "KRX"]["batch_id"])


@pytest.mark.asyncio
async def test_opening_minute_selects_new_session(dependencies):
    _, _, kis = dependencies
    result = await reader.read_minute_chart(
        market="kr",
        symbol="005930",
        period="5m",
        count=200,
        now=OPEN + timedelta(seconds=30),
    )
    assert result.status.key["session"] == "KRX_REGULAR"
    assert result.status.state == "complete"
    assert result.frame.empty
    kis.inquire_minute_chart.assert_not_awaited()


@pytest.mark.asyncio
async def test_disabled_collection_returns_partial_without_request(
    dependencies, monkeypatch
):
    from app.core.config import settings

    db, redis, kis = dependencies
    monkeypatch.setattr(settings, "RESEARCH_MINUTES_INGEST_ENABLED", False)
    db.seed(0)
    result = await reader.read_minute_chart(
        market="kr",
        symbol="005930",
        period="5m",
        count=200,
        now=OPEN + timedelta(hours=4, seconds=11),
    )
    assert result.status.state == "failed"
    assert result.frame["close"].tolist() == [10]
    assert not redis.records
    kis.inquire_minute_chart.assert_not_awaited()


@pytest.mark.asyncio
async def test_short_kr_symbol_reads_canonical_rows(dependencies):
    db, _, _ = dependencies
    db.seed(0)
    result = await reader.read_minute_chart(
        market="kr",
        symbol="5930",
        period="1m",
        count=1,
        now=OPEN + timedelta(minutes=1, seconds=11),
    )
    assert result.status.state == "complete"
    assert result.status.key["symbol"] == "005930"


@pytest.mark.asyncio
async def test_web_unregistered_us_returns_failed_status(dependencies, monkeypatch):
    from app.services.us_symbol_universe_service import USSymbolNotRegisteredError

    monkeypatch.setattr(
        reader,
        "get_us_exchange_by_symbol",
        AsyncMock(side_effect=USSymbolNotRegisteredError("unregistered")),
    )
    web = await get_stock_detail_candles(
        "us", "AAPL", object(), period="1m", venue=None
    )
    assert web.minute_read.state == "failed"
    assert web.candles == []


@pytest.mark.asyncio
async def test_bucket_turnover_is_unknown_if_any_minute_value_is_unknown(dependencies):
    db, _, _ = dependencies
    for minute in range(5):
        db.seed(minute)
    db.rows[OPEN, "005930", "KRX"]["value"] = None
    result = await reader.read_minute_chart(
        market="kr",
        symbol="005930",
        period="5m",
        count=1,
        now=OPEN + timedelta(minutes=5, seconds=11),
    )
    assert pd.isna(result.frame["value"].iloc[0])


@pytest.mark.asyncio
async def test_chart_identifies_research_store_with_mixed_providers(
    dependencies, monkeypatch
):
    db, _, _ = dependencies
    db.seed(0)
    db.seed(1)
    db.rows[OPEN, "005930", "KRX"]["source"] = "KIWOOM"
    db.rows[OPEN + MINUTE, "005930", "KRX"]["source"] = "KIS"
    real_read = reader.read_minute_chart

    async def read_at_fixed_time(**kwargs):
        kwargs["count"] = 2
        return await real_read(**kwargs, now=OPEN + 2 * MINUTE + timedelta(seconds=11))

    monkeypatch.setattr(reader, "read_minute_chart", read_at_fixed_time)
    mcp = await _get_ohlcv_impl("005930", market="kr", period="1m", count=2)
    web = await get_stock_detail_candles(
        "kr", "005930", object(), period="1m", venue=None
    )
    assert mcp["source"] == web.source == "research"
    assert mcp["minute_read"]["providers"] == ["KIS", "KIWOOM"]
    assert web.minute_read.providers == ["KIS", "KIWOOM"]


@pytest.mark.asyncio
async def test_legacy_kis_nxt_row_is_visible_in_post_session(dependencies):
    db, _, kis = dependencies
    db.seed(400, venue="NTX", session="UNKNOWN")
    db.rows[OPEN + 400 * MINUTE, "005930", "NTX"]["source"] = "KIS"
    result = await reader.read_minute_chart(
        market="kr",
        symbol="005930",
        period="1m",
        count=1,
        venue="NTX",
        now=OPEN + 401 * MINUTE + timedelta(seconds=11),
    )
    assert result.status.state == "complete"
    kis.inquire_minute_chart.assert_not_awaited()


@pytest.mark.asyncio
async def test_active_pilot_yields_sync_page_to_collector(dependencies, monkeypatch):
    from app.services import kis_p2_active

    _, _, kis = dependencies
    monkeypatch.setattr(kis_p2_active, "pilot_active", AsyncMock(return_value=True))
    result = await reader.read_minute_chart(
        market="kr",
        symbol="005930",
        period="1m",
        count=1,
        now=OPEN + MINUTE + timedelta(seconds=11),
    )
    kis.inquire_minute_chart.assert_not_awaited()
    assert result.status.missing_minutes == 1
