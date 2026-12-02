from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from app.services import collection_usage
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
        self.statements: list[str] = []

    def begin(self) -> _Transaction:
        return _Transaction()

    async def execute(self, statement, params=None):
        sql = str(statement).strip()
        self.statements.append(sql)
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
        return _Result()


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


@pytest.mark.asyncio
async def test_counter_fails_open_when_redis_is_unavailable(monkeypatch):
    async def unavailable():
        raise OSError("redis down")

    monkeypatch.setattr(collection_usage, "_get_redis_client", unavailable)
    monkeypatch.setattr(collection_usage, "_redis_client", None)

    await collection_usage.record_collection_reader_hits("kr_candles_1m")

    async def available_but_down():
        return _BrokenRedis()

    monkeypatch.setattr(collection_usage, "_get_redis_client", available_but_down)
    await collection_usage.record_collection_reader_hits("kr_candles_1m")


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
    select_statements = [
        s for s in connection.statements if s.startswith(("SELECT ", "WITH "))
    ]
    assert len(select_statements) == len(diagnostic._COLLECTIONS)
    assert all(
        "WHERE " in sql and ":start_day" in sql and ":end_day" in sql
        for sql in select_statements
    )
    assert all(
        not any(
            token in sql.upper().split()
            for token in ("INSERT", "UPDATE", "DELETE", "TRUNCATE")
        )
        for sql in select_statements
    )
    assert "SET TRANSACTION READ ONLY" in connection.statements
    assert "SET LOCAL statement_timeout = '8s'" in connection.statements
