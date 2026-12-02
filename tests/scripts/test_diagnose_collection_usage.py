from __future__ import annotations

import asyncio
import re
import time
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.dialects import postgresql

from app.services import collection_usage
from app.services.candidate_scoring import changes, provisional
from app.services.research_candles import minute_read_through
from app.services.research_candles.minute_requests import RequestKey
from scripts import diagnose_collection_usage as diagnostic


class _Mappings:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def all(self) -> list[dict[str, Any]]:
        return self._rows

    def __iter__(self):
        return iter(self._rows)


class _Result:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self._rows = rows or []

    def mappings(self) -> _Mappings:
        return _Mappings(self._rows)


class _Transaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


class _Connection:
    def __init__(self) -> None:
        self.statements: list[Any] = []

    def begin(self) -> _Transaction:
        return _Transaction()

    async def execute(self, statement, params=None):
        sql = str(statement).strip()
        self.statements.append(statement)
        if sql in {
            "SET TRANSACTION READ ONLY",
            "SET LOCAL statement_timeout = '8s'",
        }:
            return _Result()
        if sql.startswith(("SELECT ", "WITH ")):
            return _Result(
                [
                    {
                        "day": date(2026, 11, 27),
                        "rows": 4,
                        "distinct_symbols": 2,
                        "late_rows": 1,
                        "late_eligible": 4,
                        "gap_rate": 0.0,
                    }
                ]
            )
        raise AssertionError(f"unexpected diagnostic statement: {sql}")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("market", "venue", "session", "collection"),
    [
        ("kr", "KRX", "KRX_REGULAR", "kr_candles_1m"),
        ("us", "NASD", "US_REGULAR", "us_candles_1m"),
    ],
)
async def test_minute_chart_reads_record_collection_usage(
    monkeypatch, market, venue, session, collection
):
    db = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(mappings=lambda: []))
    )
    record_hits = AsyncMock()
    monkeypatch.setattr(
        minute_read_through, "record_collection_reader_hits", record_hits
    )
    key = RequestKey(
        market=market,
        symbol="005930" if market == "kr" else "AAPL",
        venue=venue,
        session=session,
    )

    assert (
        await minute_read_through._rows(
            db,
            key,
            datetime(2026, 12, 2, tzinfo=UTC),
            datetime(2026, 12, 2, 0, 1, tzinfo=UTC),
        )
        == []
    )
    record_hits.assert_awaited_once_with(collection)


class _Redis:
    async def get(self, _key: str) -> str | None:
        return "2026-12-02T09:00:00+09:00" if ":last_hit:" in _key else "3"


class _BrokenPipeline:
    def incr(self, _key: str):
        return self

    def expire(self, _key: str, _seconds: int):
        return self

    def set(self, _key: str, _value: str, *, ex: int):
        return self

    async def execute(self):
        raise OSError("redis unavailable")


class _BrokenRedis:
    def pipeline(self, *, transaction: bool):
        return _BrokenPipeline()


class _StalledPipeline(_BrokenPipeline):
    async def execute(self):
        await asyncio.Event().wait()


class _StalledRedis:
    def pipeline(self, *, transaction: bool):
        return _StalledPipeline()


class _ScanResult:
    def mappings(self):
        return _Mappings([])

    def all(self):
        return []


class _ScanDb:
    async def scalar(self, *_args, **_kwargs):
        return True

    async def execute(self, *_args, **_kwargs):
        return _ScanResult()


@pytest.mark.asyncio
async def test_counter_fails_open_when_redis_is_unavailable(monkeypatch):
    async def unavailable():
        raise OSError("redis down")

    monkeypatch.setattr(collection_usage, "_get_redis_client", unavailable)
    monkeypatch.setattr(collection_usage, "_redis_client", None)

    await asyncio.wait_for(
        collection_usage.record_collection_reader_hits("kr_candles_1m"), timeout=0.6
    )

    async def available_but_down():
        return _BrokenRedis()

    monkeypatch.setattr(collection_usage, "_get_redis_client", available_but_down)
    await collection_usage.record_collection_reader_hits("kr_candles_1m")


@pytest.mark.asyncio
async def test_counter_times_out_quickly_when_redis_stalls(monkeypatch):
    async def stalled():
        return _StalledRedis()

    monkeypatch.setattr(collection_usage, "_get_redis_client", stalled)
    started = time.monotonic()

    await asyncio.wait_for(
        collection_usage.record_collection_reader_hits("kr_candles_1m"), timeout=0.6
    )

    assert time.monotonic() - started < 0.5


@pytest.mark.asyncio
async def test_report_has_seven_day_collection_and_reader_shape():
    connection = _Connection()
    report = await diagnostic.build_report(
        date(2026, 12, 2), connection=connection, redis_client=_Redis()
    )

    assert report["window_days"] == 7
    assert set(report["collections"]) == set(diagnostic._COLLECTIONS)
    sample = report["collections"]["research.kr_candles_1m"]
    assert len(sample["days"]) == 7
    populated = next(day for day in sample["days"] if day["date"] == "2026-11-27")
    assert populated == {
        "date": "2026-11-27",
        "rows": 4,
        "distinct_symbols": 2,
        "late_rate": 0.25,
        "gap_rate": 0.0,
    }
    assert sample["reader"]["hits_by_day"]["2026-12-02"] == 3
    assert sample["reader"]["last_hit"] == "2026-12-02T09:00:00+09:00"
    strings = [str(statement).strip() for statement in connection.statements]
    setup_statements = {
        "SET TRANSACTION READ ONLY",
        "SET LOCAL statement_timeout = '8s'",
    }
    assert strings.count("SET TRANSACTION READ ONLY") == 1
    assert strings.count("SET LOCAL statement_timeout = '8s'") == 1
    select_statements = [s for s in strings if s.startswith(("SELECT ", "WITH "))]
    assert len(select_statements) == len(diagnostic._COLLECTIONS)
    assert all(
        "WHERE " in sql and ":start_day" in sql and ":end_day" in sql
        for sql in select_statements
    )
    assert all(
        statement in setup_statements or statement.startswith(("SELECT ", "WITH "))
        for statement in strings
    )
    assert all(
        re.search(r"\b(?:INSERT|UPDATE|DELETE|TRUNCATE)\b", statement, re.IGNORECASE)
        is None
        for statement in strings
    )


@pytest.mark.asyncio
async def test_time_bounds_compile_to_postgresql_binds():
    connection = _Connection()
    await diagnostic._read_collection(
        connection,
        "research.kr_rsi_5m",
        diagnostic._COLLECTIONS["research.kr_rsi_5m"],
        date(2026, 11, 26),
        date(2026, 12, 3),
    )
    statement = connection.statements[0]
    compiled = statement.compile(dialect=postgresql.dialect())

    assert "CAST(:start_day AS timestamp)" in str(statement)
    assert "CAST(:end_day AS timestamp)" in str(statement)
    assert "start_day" in compiled.params
    assert "end_day" in compiled.params
    assert "::timestamp" not in compiled.string


@pytest.mark.asyncio
async def test_lateness_and_receipt_denominators_use_valid_timing_evidence():
    connection = _Connection()
    await diagnostic.build_report(
        date(2026, 12, 2), connection=connection, redis_client=_Redis()
    )
    sql = [str(statement) for statement in connection.statements]

    assert "interval '70 seconds'" in next(
        query for query in sql if "FROM research.kr_candles_1m" in query
    )
    for collection, timing in (
        ("research.toss_sector_ranking_snapshots", "provider_time"),
        ("public.market_events", "release_time_utc"),
        ("research.kr_auction_observations", "provider_time_utc"),
    ):
        query = next(item for item in sql if f"FROM {collection}" in item)
        assert (
            f"CASE WHEN {timing} IS NOT NULL AND first_received_at IS NOT NULL" in query
        )


@pytest.mark.asyncio
async def test_crypto_day_grouping_and_bounds_are_explicitly_utc():
    connection = _Connection()
    await diagnostic._read_collection(
        connection,
        "public.crypto_candles_1m",
        diagnostic._COLLECTIONS["public.crypto_candles_1m"],
        date(2026, 11, 26),
        date(2026, 12, 3),
    )
    sql = str(connection.statements[0])

    assert "(c.time AT TIME ZONE 'UTC')::date AS day" in sql
    assert "AT TIME ZONE 'UTC'" in sql


@pytest.mark.asyncio
async def test_toss_counters_follow_receipt_source_queries(monkeypatch):
    calls: list[tuple[str, ...]] = []

    async def capture(*names: str):
        calls.append(names)

    monkeypatch.setattr(changes, "record_collection_reader_hits", capture)
    cutoff = datetime(2026, 12, 2, tzinfo=UTC)
    async for _ in changes.scan_receipts(
        _ScanDb(), "kr", {"005930"}, cutoff, cutoff, cutoff
    ):
        pass

    assert ("toss_investor_ranking_snapshots", "toss_investor_ranking_rows") in calls
    assert (
        "toss_sector_ranking_snapshots",
        "toss_sector_ranking_rows",
        "toss_sector_members",
        "toss_sector_tree_versions",
    ) in calls


@pytest.mark.asyncio
async def test_upbit_intraday_reader_counts_crypto_minute_collection(monkeypatch):
    calls: list[tuple[str, ...]] = []

    async def capture(*names: str):
        calls.append(names)

    async def first_session(*_args):
        return None

    def minute_prices(*_args, **_kwargs):
        return {}, {}

    async def no_trades(*_args, **_kwargs):
        return set()

    monkeypatch.setattr(provisional, "record_collection_reader_hits", capture)
    monkeypatch.setattr(provisional, "_first_minute_session", first_session)
    monkeypatch.setattr(provisional, "minute_prices", minute_prices)
    monkeypatch.setattr(provisional, "_trade_bars_today", no_trades)
    await provisional._read_intraday(
        _ScanDb(),
        "upbit",
        datetime(2026, 12, 2, tzinfo=UTC),
        ["KRW-BTC"],
        provisional.MinuteWindow(None, None, date(2026, 12, 2)),
        {},
    )

    assert calls == [("crypto_candles_1m",)]


@pytest.mark.asyncio
async def test_sector_strength_does_not_count_unread_toss_tables(monkeypatch):
    calls: list[tuple[str, ...]] = []

    async def capture(*names: str):
        calls.append(names)

    async def no_sector(*_args, **_kwargs):
        return SimpleNamespace(
            event_at=None,
            state="unavailable",
            reason="no_data",
            points={},
            first_stored_session=None,
            loaded_symbols=set(),
        )

    monkeypatch.setattr(provisional, "record_collection_reader_hits", capture)
    monkeypatch.setattr(
        "app.services.invest_sector_strength.sector_strength_at", no_sector
    )
    await provisional._add_sector_strength(
        None, "kr", datetime(2026, 12, 2, tzinfo=UTC), {}
    )

    assert calls == []
