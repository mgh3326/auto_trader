import asyncio
import json
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from app.services import upbit_market_snapshot as snapshot


class _Response:
    def __init__(self, payload):
        self.content = (
            payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        )

    def raise_for_status(self):
        return None


class _Client:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def get(self, url, params=None):
        if url.endswith("/market/all"):
            return _Response(
                [
                    {"market": "KRW-AAA", "korean_name": "가", "english_name": "A"},
                    {"market": "KRW-BBB", "korean_name": "나", "english_name": "B"},
                ]
            )
        return _Response(
            b'[{"market":"KRW-AAA","trade_timestamp":1796947200000,"trade_price":12.340001,"signed_change_rate":0.012345,"acc_trade_price_24h":123456789012345.6789,"acc_trade_volume_24h":2.00000001},{"market":"KRW-BBB","trade_timestamp":1796947200000,"trade_price":1,"signed_change_rate":-0.1,"acc_trade_price_24h":2,"acc_trade_volume_24h":3}]'
        )


@pytest.mark.asyncio
async def test_upbit_recorded_shape_fixture_preserves_decimal_ticker_values(
    monkeypatch,
):
    monkeypatch.setattr(snapshot.httpx, "AsyncClient", lambda **kwargs: _Client())
    rows, status = await snapshot._fetch()
    assert status == {"status": "complete", "row_count": 2, "market_count": 2}
    first = rows[0]
    assert first["market"] == "KRW-AAA"
    assert first["trade_price"] == Decimal("12.340001")
    assert first["acc_trade_price_24h"] == Decimal("123456789012345.6789")
    assert first["acc_trade_volume_24h"] == Decimal("2.00000001")
    assert first["provider_time"].tzinfo is not None
    assert first["first_received_at"].tzinfo is not None


class _Rows(list):
    def mappings(self):
        return self

    def one_or_none(self):
        return self[0] if self else None


class _SnapshotDB:
    def __init__(self):
        self.header = None
        self.rows = []
        self.statements = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def execute(self, statement, params=None):
        sql = str(statement)
        self.statements.append(sql)
        if "SELECT * FROM public.upbit_market_snapshots" in sql:
            return _Rows([self.header] if self.header else [])
        if "pg_advisory_xact_lock" in sql or "SET LOCAL lock_timeout" in sql:
            return _Rows()
        if "INSERT INTO public.upbit_market_snapshots" in sql:
            self.header = {
                "snapshot_id": params["id"],
                "first_received_at": params["received"],
                "published_at": datetime.now(UTC),
                "market_status": json.loads(params["status"]),
            }
            return _Rows()
        if "INSERT INTO public.upbit_market_snapshot_rows" in sql:
            self.rows.extend(params)
            return _Rows()
        if "SELECT * FROM public.upbit_market_snapshot_rows" in sql:
            rows = list(self.rows)
            if "ORDER BY signed_change_rate DESC" in sql:
                rows.sort(key=lambda row: (-row["signed_change_rate"], row["market"]))
            return _Rows(rows)
        raise AssertionError(sql)

    async def commit(self):
        return None


@pytest.mark.asyncio
async def test_recorded_ticker_fixture_runs_full_rankings_response(monkeypatch):
    rows = [
        {
            "market": "KRW-AAA",
            "korean_name": "가",
            "english_name": "A",
            "trade_price": Decimal("10.1"),
            "signed_change_rate": Decimal("0.05"),
            "acc_trade_price_24h": Decimal("100.0001"),
            "acc_trade_volume_24h": Decimal("1.25"),
            "provider_time": datetime.now(UTC),
            "first_received_at": datetime.now(UTC),
        },
        {
            "market": "KRW-BBB",
            "korean_name": "나",
            "english_name": "B",
            "trade_price": Decimal("2.2"),
            "signed_change_rate": Decimal("-0.03"),
            "acc_trade_price_24h": Decimal("200.0002"),
            "acc_trade_volume_24h": Decimal("9.5"),
            "provider_time": datetime.now(UTC),
            "first_received_at": datetime.now(UTC),
        },
    ]
    db = _SnapshotDB()
    monkeypatch.setattr(snapshot, "AsyncSessionLocal", lambda: db)
    monkeypatch.setattr(
        snapshot,
        "_fetch",
        AsyncMock(return_value=(rows, {"status": "complete"})),
    )
    result = await snapshot.get_snapshot(limit=2)
    assert result is not None
    assert [row["market"] for row in result["rankings"]["gainers"]] == [
        "KRW-AAA",
        "KRW-BBB",
    ]
    assert [row["market"] for row in result["rankings"]["losers"]] == [
        "KRW-BBB",
        "KRW-AAA",
    ]
    assert result["rankings"]["traded_value"][0]["acc_trade_price_24h"] == "200.0002"


@pytest.mark.asyncio
async def test_stale_snapshot_refresh_queues_before_db_checkout(monkeypatch):
    db = _SnapshotDB()
    calls = 0

    async def fetch():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)
        return ([], {"status": "complete"})

    monkeypatch.setattr(snapshot, "AsyncSessionLocal", lambda: db)
    monkeypatch.setattr(snapshot, "_fetch", fetch)
    first, second = await asyncio.gather(
        snapshot.get_snapshot(), snapshot.get_snapshot()
    )
    assert calls == 1
    assert first is not None and second is not None
    assert any("SET LOCAL lock_timeout = '5s'" in sql for sql in db.statements)
