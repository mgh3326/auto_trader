"""Exercise the authenticated route through fixture paging and stored rankings."""

import asyncio
import importlib.util
import io
import json
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.middleware.auth import AuthMiddleware
from app.routers.market_snapshot import router
from app.services.kr_market_daily import snapshot

pytestmark = pytest.mark.unit
PATH = "/trading/api/market-snapshot/kr"
TOKEN = {"X-Snapshot-Test-Token": "test-token"}
PAGE_FILE = (
    Path(__file__).parents[1] / "fixtures/kr_market_daily/market_snapshot_pages.json"
)


class Result(list):
    def mappings(self):
        return self

    def first(self):
        return next(iter(self), None)

    def one(self):
        (row,) = self
        return row


class SnapshotDB:
    def __init__(self):
        self.now = datetime(2026, 12, 11, 8, tzinfo=UTC)
        self.headers = []
        self.rows = []

    def begin(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    async def execute(self, statement, params=None):
        sql = str(statement)
        if statement is snapshot._LOCK:
            return Result()
        if statement is snapshot._LATEST:
            if not self.headers:
                return Result()
            header = self.headers[-1]
            return Result([dict(header, read_at=self.now)])
        if statement is snapshot._PUBLISH:
            header = dict(
                params,
                published_at=self.now,
                market_status=json.loads(params["market_status"]),
            )
            self.headers.append(header)
            return Result([header])
        if statement is snapshot._INSERT_ROWS:
            self.rows.extend(params)
            return Result()
        if statement is snapshot._READ_ROWS:
            return Result(
                row for row in self.rows if row["snapshot_id"] == params["snapshot_id"]
            )
        if "SELECT count(*) AS total_count" in sql:
            rows = [
                row for row in self.rows if row["snapshot_id"] == params["snapshot_id"]
            ]
            return Result(
                [
                    {
                        "total_count": len(rows),
                        "provider_time_min": min(
                            (row["provider_time"] for row in rows), default=None
                        ),
                        "provider_time_max": max(
                            (row["provider_time"] for row in rows), default=None
                        ),
                    }
                ]
            )
        if "ORDER BY" in sql and "kr_market_snapshot_rows" in sql:
            match = re.search(r"ORDER BY (\w+) (ASC|DESC)", sql)
            assert match
            column, order = match.groups()
            rows = [
                row for row in self.rows if row["snapshot_id"] == params["snapshot_id"]
            ]
            rows.sort(key=lambda row: (row[column], row["market"], row["symbol"]))
            if order == "DESC":
                # The database's secondary market/symbol keys remain ascending.
                rows.sort(key=lambda row: row[column], reverse=True)
            return Result(rows[params["offset"] : params["offset"] + params["limit"]])
        if statement is snapshot._PREVIOUS_VOLUMES:
            assert params["day"].isoformat() == "2026-12-10"
            return Result(
                [
                    SimpleNamespace(symbol="005930", volume=Decimal("7398318")),
                    SimpleNamespace(symbol="108490", volume=Decimal("103628.5")),
                    SimpleNamespace(symbol="496020", volume=Decimal("0")),
                ]
            )
        raise AssertionError(statement)


class Naver:
    def __init__(self):
        self.pages = json.loads(PAGE_FILE.read_text())
        self.calls = []
        self.fail = set()

    async def get_json(self, url, params, error):
        await asyncio.sleep(0)
        market = url.rsplit("/", 1)[-1]
        assert url == f"https://m.stock.naver.com/api/stocks/marketValue/{market}"
        assert params["pageSize"] == "100"
        key = f"{market}/{params['page']}"
        self.calls.append(key)
        if key in self.fail:
            raise error("503")
        return self.pages[key]


@pytest_asyncio.fixture
async def surface(monkeypatch):
    app = FastAPI()
    app.include_router(router)
    app.add_middleware(AuthMiddleware)
    db, naver = SnapshotDB(), Naver()
    monkeypatch.setattr(snapshot, "_local_lock", asyncio.Lock())
    monkeypatch.setattr(snapshot, "AsyncSessionLocal", lambda: db)
    monkeypatch.setattr(snapshot, "_Client", lambda: naver)
    monkeypatch.setattr(settings, "RESEARCH_MINUTES_INGEST_ENABLED", True)
    monkeypatch.setattr(settings, "RESEARCH_MINUTES_INGEST_TOKEN", "test-token")
    monkeypatch.setattr(
        settings, "RESEARCH_MINUTES_INGEST_TOKEN_HEADER", next(iter(TOKEN))
    )
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as client:
        yield client, db, naver


@pytest.mark.asyncio
async def test_snapshot_paging_rankings_and_concurrent_reuse(surface):
    client, db, naver = surface
    assert (
        await client.get(PATH + "?stored_only=true", headers=TOKEN)
    ).status_code == 404
    assert naver.calls == []
    response, second = await asyncio.gather(
        client.get(PATH, headers=TOKEN), client.get(PATH + "?limit=1", headers=TOKEN)
    )
    assert response.status_code == second.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    data, limited = response.json(), second.json()
    assert naver.calls == ["KOSPI/1", "KOSPI/2", "KOSDAQ/1"]
    assert data["snapshot_id"] == limited["snapshot_id"]
    assert data["row_count"] == 4
    assert data["source"] == "naver_market_value"
    assert data["first_received_at"] is not None
    assert datetime.fromisoformat(data["provider_time_min"]).second == 54
    assert datetime.fromisoformat(data["provider_time_max"]).second == 24
    assert data["breadth"] == {"advancers": 1, "decliners": 2, "unchanged": 1}
    assert {s["status"] for s in data["market_status"].values()} == {"complete"}
    assert [r["symbol"] for r in data["top_gainers"]] == ["108490"]
    assert [r["symbol"] for r in data["top_losers"]] == ["000660", "005930"]
    assert data["top_trading_value"][0]["symbol"] == "000660"
    assert [r["symbol"] for r in limited["top_trading_value"]] == ["000660"]
    assert (
        data["top_trading_value"][1]["accumulated_trading_value_krw"] == "2620787000000"
    )
    ratios = data["volume_surge"]
    assert [(r["symbol"], r["volume_surge"]) for r in ratios] == [
        ("108490", "4"),
        ("005930", "2"),
        ("000660", None),
        ("496020", None),
    ]
    assert ratios[2]["volume_surge_reason"] == "previous_volume_missing"
    assert ratios[3]["volume_surge_reason"] == "previous_volume_nonpositive"

    db.now += timedelta(seconds=59)
    reused = await client.get(PATH, headers=TOKEN)
    assert reused.json()["snapshot_id"] == data["snapshot_id"]
    db.now += timedelta(seconds=1)
    stored = await client.get(PATH + "?stored_only=true", headers=TOKEN)
    assert stored.json()["snapshot_id"] == data["snapshot_id"]
    assert len(naver.calls) == 3
    refreshed = await client.get(PATH, headers=TOKEN)
    assert refreshed.json()["snapshot_id"] != data["snapshot_id"]
    assert len(naver.calls) == 6


@pytest.mark.asyncio
async def test_rows_view_returns_full_count_exact_values_and_stable_pages(surface):
    client, _, _ = surface
    response = await client.get(
        PATH + "?view=rows&sort=traded_value&dir=desc&limit=2&offset=1",
        headers=TOKEN,
    )
    assert response.status_code == 200
    data = response.json()
    assert data["total_count"] == 4
    assert data["limit"] == 2
    assert data["offset"] == 1
    assert data["sort"] == "traded_value"
    assert data["dir"] == "desc"
    assert [row["symbol"] for row in data["rows"]] == ["005930", "108490"]
    assert data["rows"][0]["accumulated_trading_value_krw"] == "2620787000000"
    assert data["rows"][0]["market_cap_krw"] == "1033622057894400"
    assert data["published_at"] is not None
    assert data["first_received_at"] is not None
    assert data["provider_time_min"] == "2026-12-11T16:50:54+09:00"
    assert data["provider_time_max"] == "2026-12-11T16:51:24+09:00"

    ascending = await client.get(
        PATH + "?view=rows&sort=volume&dir=asc&limit=2", headers=TOKEN
    )
    assert [row["symbol"] for row in ascending.json()["rows"]] == [
        "496020",
        "108490",
    ]
    market_cap = await client.get(
        PATH + "?view=rows&sort=market_cap&dir=asc&limit=1", headers=TOKEN
    )
    assert market_cap.json()["rows"][0]["symbol"] == "496020"
    change_rate = await client.get(
        PATH + "?view=rows&sort=change_rate&dir=asc&limit=1", headers=TOKEN
    )
    assert change_rate.json()["rows"][0]["symbol"] == "000660"


@pytest.mark.asyncio
async def test_rows_view_validates_limit_and_offset(surface):
    client, _, _ = surface
    assert (
        await client.get(PATH + "?view=rows&limit=501", headers=TOKEN)
    ).status_code == 422
    assert (
        await client.get(PATH + "?view=rows&offset=-1", headers=TOKEN)
    ).status_code == 422


@pytest.mark.parametrize(
    ("page", "market", "status", "count", "snapshot_count"),
    [("KOSDAQ/1", "KOSDAQ", "failed", 0, 3), ("KOSPI/2", "KOSPI", "partial", 2, 3)],
)
@pytest.mark.asyncio
async def test_market_failure_is_visible(
    surface, page, market, status, count, snapshot_count
):
    client, _, naver = surface
    naver.fail.add(page)
    response = await client.get(PATH, headers=TOKEN)
    assert response.status_code == 200
    result = response.json()
    market_status = result["market_status"][market]
    assert market_status["status"] == status
    assert market_status["row_count"] == count
    assert market_status["reason"] == "provider_request_failed"
    assert result["row_count"] == snapshot_count


@pytest.mark.asyncio
async def test_research_minutes_gate_applies_before_fetch(surface, monkeypatch):
    client, _, naver = surface
    assert (await client.get(PATH)).status_code == 401
    monkeypatch.setattr(settings, "RESEARCH_MINUTES_INGEST_ENABLED", False)
    assert (await client.get(PATH, headers=TOKEN)).status_code == 404
    assert naver.calls == []


def test_append_only_migration_shape():
    path = (
        Path(__file__).parents[2]
        / "alembic/versions/20261211_hk8724_kr_market_snapshot.py"
    )
    spec = importlib.util.spec_from_file_location("market_snapshot_migration", path)
    assert spec and spec.loader
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    output = io.StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": output}
    )
    migration.op = Operations(context)
    migration.upgrade()
    sql = output.getvalue()
    assert len(migration.revision) <= 32
    assert migration.down_revision == "20261211_hk8674_receipt_idx"
    for table in ("public.kr_market_snapshots", "public.kr_market_snapshot_rows"):
        assert f"CREATE TABLE {table} (" in sql
        assert (
            "BEFORE UPDATE OR DELETE OR TRUNCATE"
            f"\n            ON {table} FOR EACH STATEMENT"
        ) in sql
    for column in (
        "price",
        "change_rate_pct",
        "accumulated_volume",
        "accumulated_trading_value_krw",
        "market_cap_krw",
    ):
        assert f"{column} NUMERIC NOT NULL" in sql
    assert "REFERENCES public.kr_market_snapshots(snapshot_id)" in sql
    assert "rolname = 'at_app'" in sql
    assert "rolname = 'at_factortrail_reader'" in sql
    assert (
        "GRANT SELECT, INSERT ON public.kr_market_snapshots, public.kr_market_snapshot_rows TO at_app"
        in sql
    )
    assert (
        "GRANT SELECT ON public.kr_market_snapshots, public.kr_market_snapshot_rows TO at_factortrail_reader"
        in sql
    )
    assert sql.count("JSONB") == 1  # Normalized status only.


@pytest.mark.parametrize("field", ["stockName", "stockEndType"])
@pytest.mark.asyncio
async def test_unstorable_provider_text_preserves_healthy_pages(surface, field):
    client, db, naver = surface
    row = naver.pages["KOSPI/2"]["stocks"][0]
    row[field] += "\x00"
    data = (await client.get(PATH, headers=TOKEN)).json()
    assert data["market_status"]["KOSPI"]["status"] == "partial"
    assert data["market_status"]["KOSPI"]["reason"] == "invalid_provider_page"
    assert data["market_status"]["KOSDAQ"]["status"] == "complete"
    assert len(db.rows) == 3


@pytest.mark.asyncio
async def test_page_budget_still_publishes_other_market(surface, monkeypatch):
    client, _, naver = surface
    monkeypatch.setattr(snapshot, "_MAX_MARKET_PAGES", 1, raising=False)
    data = (await client.get(PATH, headers=TOKEN)).json()
    assert naver.calls == ["KOSPI/1", "KOSDAQ/1"]
    assert data["market_status"]["KOSPI"]["status"] == "partial"
    assert data["market_status"]["KOSPI"]["reason"] == "provider_budget_exhausted"
    assert data["market_status"]["KOSDAQ"]["status"] == "complete"


@pytest.mark.asyncio
async def test_market_time_budget_still_publishes_other_market(surface, monkeypatch):
    client, _, naver = surface
    get_json = naver.get_json

    async def slow_kospi(url, params, error):
        if url.endswith("/KOSPI"):
            await asyncio.sleep(0.05)
        return await get_json(url, params, error)

    monkeypatch.setattr(naver, "get_json", slow_kospi)
    monkeypatch.setattr(snapshot, "_MARKET_TIMEOUT_SECONDS", 0.01, raising=False)
    data = (await client.get(PATH, headers=TOKEN)).json()
    assert data["market_status"]["KOSPI"]["status"] == "failed"
    assert data["market_status"]["KOSPI"]["reason"] == "provider_budget_exhausted"
    assert data["market_status"]["KOSDAQ"]["status"] == "complete"


def test_previous_volume_requires_volume_specific_evidence():
    import sqlite3

    # Run the selection predicates against synthetic facts, adapting only
    # PostgreSQL's DISTINCT ON and array membership for the SQLite test backend.
    sql = str(snapshot._PREVIOUS_VOLUMES).replace("DISTINCT ON (c.symbol) ", "")
    sql = sql.replace(
        "= ANY(CAST(:symbols AS text[]))", "IN ('005930', '000660', '108490')"
    )
    with sqlite3.connect(":memory:") as db:
        db.executescript("""
            ATTACH DATABASE ':memory:' AS public;
            CREATE TABLE public.kr_candles_1d (
                symbol TEXT, time TEXT, venue TEXT, volume INTEGER, close INTEGER,
                source TEXT, ingested_at TEXT
            );
            INSERT INTO public.kr_candles_1d VALUES
                ('005930', '2026-12-10', 'KRX', 90, 1000, 'kis', '2026-12-11'),
                ('000660', '2026-12-10', 'KRX', 80, 1000, 'kis', '2026-12-11'),
                ('108490', '2026-12-10', 'KRX', 70, 1000, 'kis', '2026-12-11');
            CREATE TABLE public.krx_official_daily (
                symbol TEXT, session_date TEXT, first_received_at TEXT,
                volume INTEGER, close_price INTEGER
            );
            INSERT INTO public.krx_official_daily VALUES
                ('005930', '2026-12-10', '2026-12-11', 99, 1000),
                ('000660', '2026-12-10', '2026-12-11', 80, 1000);
            CREATE TABLE public.kr_candles_1d_revisions (
                symbol TEXT, time TEXT, venue TEXT, kind TEXT,
                new_volume INTEGER, new_source TEXT
            );
            INSERT INTO public.kr_candles_1d_revisions VALUES
                ('005930', '2026-12-10', 'KRX', 'change', 90, 'kis'),
                ('108490', '2026-12-10', 'KRX', 'confirmation', 70, 'kis');
        """)
        result = db.execute(
            sql, {"day": "2026-12-10", "start": "2026-12-10", "end": "2026-12-11"}
        ).fetchall()
    assert result == [("000660", 80), ("108490", 70)]
