"""hk 7095: what a daily candle upsert sends, and what it costs, without a database.

The behaviour on PostgreSQL (revisions, no-op rewrites, locking) is covered by
``tests/services/daily_candles/test_daily_candle_receipts_db.py`` in CI, which
also times the new write against the previous single-statement upsert.
"""

from __future__ import annotations

import re
import time
import warnings
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.dialects.postgresql.asyncpg import dialect as asyncpg_dialect

from app.services.daily_candles.repository import (
    _WRITE_PLANS,
    DailyCandleRow,
    DailyCandlesRepository,
    MarketKey,
    _build_change_sql,
    _build_insert_sql,
)

pytestmark = pytest.mark.unit


class _Session:
    """Records each execute; reports the row count the driver would."""

    def __init__(self, rowcounts: tuple[int, ...] = (-1, -1)) -> None:
        self.calls: list[tuple[str, list[dict[str, Any]]]] = []
        self._rowcounts = rowcounts

    async def execute(self, statement: Any, params: Any) -> SimpleNamespace:
        count = self._rowcounts[len(self.calls) % len(self._rowcounts)]
        self.calls.append((str(statement), params))
        return SimpleNamespace(rowcount=count)


def _rows(symbols: int, bars: int, partition: str = "NASD") -> list[DailyCandleRow]:
    start = datetime(2026, 11, 2, tzinfo=UTC)
    return [
        DailyCandleRow(
            time_utc=start + timedelta(days=day),
            symbol=f"SYM{symbol:03d}",
            partition=partition,
            open=100.0 + day,
            high=101.0 + day,
            low=99.0 + day,
            close=100.5 + day,
            adj_close=None,
            volume=1000.0,
            value=100500.0,
            source="kis",
        )
        for symbol in range(symbols)
        for day in range(bars)
    ]


@pytest.mark.parametrize("market", [MarketKey.KR, MarketKey.US, MarketKey.CRYPTO])
def test_the_insert_stamps_one_receipt_time_and_never_updates(
    market: MarketKey,
) -> None:
    sql = str(_build_insert_sql(_WRITE_PLANS[market]))
    assert "ingested_at, first_received_at" in sql
    assert sql.count("statement_timestamp()") == 2
    assert "DO NOTHING" in sql and "DO UPDATE" not in sql


@pytest.mark.parametrize("market", [MarketKey.KR, MarketKey.US, MarketKey.CRYPTO])
def test_the_change_logs_and_updates_only_a_differing_locked_row(
    market: MarketKey,
) -> None:
    plan = _WRITE_PLANS[market]
    sql = " ".join(str(_build_change_sql(plan)).split())
    assert "IS DISTINCT FROM" in sql
    assert "FOR UPDATE" in sql
    assert f"INSERT INTO public.{plan.table}_revisions" in sql
    # the bar's new write time is the revision's observation time
    assert "ingested_at = revision.observed_at" in sql
    assert "clock_timestamp()" in sql
    # the receipt time is never written after the insert
    assert "first_received_at" not in sql
    for name, _ in plan.values:
        assert f"{name} = revision.new_{name}" in sql
        assert f"prev_{name}" in sql
    assert plan.precedence in sql


@pytest.mark.parametrize(
    ("market", "settled_at"),
    [
        (
            MarketKey.KR,
            "(CAST(t.time AT TIME ZONE 'Asia/Seoul' AS date) + TIME '20:00') "
            "AT TIME ZONE 'Asia/Seoul'",
        ),
        (
            MarketKey.US,
            "(CAST(t.time AT TIME ZONE 'UTC' AS date) + TIME '21:00') "
            "AT TIME ZONE 'UTC'",
        ),
        (
            MarketKey.CRYPTO,
            "CAST(CAST(t.time AT TIME ZONE 'UTC' AS date) + 1 AS timestamp) "
            "AT TIME ZONE 'UTC'",
        ),
    ],
)
def test_an_equal_value_is_confirmed_only_across_the_settle_time(
    market: MarketKey, settled_at: str
) -> None:
    statement = _build_change_sql(_WRITE_PLANS[market])
    sql = " ".join(str(statement).split())
    assert f"t.ingested_at < {settled_at}" in sql
    assert f"clock_timestamp() >= {settled_at}" in sql
    assert "CASE WHEN held.differs THEN 'change' ELSE 'confirmation' END" in sql
    # a confirmation keeps every stored value
    for name, _ in _WRITE_PLANS[market].values:
        assert f"ELSE held.{name} END" in sql
    # the clock times in the literals are not read as bind parameters
    assert "00" not in statement.compile(dialect=asyncpg_dialect()).positiontup


def test_crypto_keeps_its_closed_same_source_rule() -> None:
    sql = str(_build_change_sql(_WRITE_PLANS[MarketKey.CRYPTO]))
    assert (
        "NOT (t.is_closed = TRUE AND CAST(:is_closed AS boolean) = TRUE "
        "AND t.source = CAST(:source AS text))"
    ) in sql


@pytest.mark.parametrize("market", [MarketKey.KR, MarketKey.US])
@pytest.mark.parametrize("update_adj_close", [True, False])
@pytest.mark.asyncio
async def test_every_bind_of_both_statements_is_in_the_payload(
    market: MarketKey, update_adj_close: bool
) -> None:
    session = _Session()
    repo = DailyCandlesRepository(session=session, batch_id="batch-1")  # type: ignore[arg-type]
    await repo.upsert_rows(
        market=market, rows=_rows(1, 2), update_adj_close=update_adj_close
    )
    assert [sql.lstrip().split()[0] for sql, _ in session.calls] == ["INSERT", "WITH"]
    for sql, payload in session.calls:
        names = set(re.findall(r"(?<![:\w]):([a-z_]+)", sql))
        assert names <= set(payload[0]), names - set(payload[0])
        assert {entry["batch_id"] for entry in payload} == {"batch-1"}
    # the driver sees one positional parameter per name
    keep = frozenset() if update_adj_close or market == MarketKey.KR else {"adj_close"}
    compiled = _build_change_sql(_WRITE_PLANS[market], keep=frozenset(keep)).compile(
        dialect=asyncpg_dialect()
    )
    assert len(compiled.positiontup) == len(set(compiled.positiontup))


@pytest.mark.asyncio
async def test_each_repository_has_its_own_batch_id_unless_given_one() -> None:
    seen = []
    for repo_id in (None, None, "daily-sync-x"):
        session = _Session()
        repo = DailyCandlesRepository(session=session, batch_id=repo_id)  # type: ignore[arg-type]
        await repo.upsert_rows(market=MarketKey.KR, rows=_rows(1, 1, "KRX"))
        await repo.upsert_rows(market=MarketKey.KR, rows=_rows(1, 1, "KRX"))
        ids = {entry["batch_id"] for _, payload in session.calls for entry in payload}
        assert len(ids) == 1
        seen.append(ids.pop())
    assert seen[0] != seen[1]
    assert seen[0].startswith("daily-upsert-")
    assert seen[2] == "daily-sync-x"


@pytest.mark.parametrize(
    ("rowcounts", "expected"),
    [((1, 0), 1), ((0, 1), 1), ((0, 0), 0), ((-1, -1), 0)],
)
@pytest.mark.asyncio
async def test_the_count_is_the_rows_inserted_plus_changed(
    rowcounts: tuple[int, int], expected: int
) -> None:
    repo = DailyCandlesRepository(session=_Session(rowcounts))  # type: ignore[arg-type]
    written = await repo.upsert_rows(market=MarketKey.KR, rows=_rows(1, 1, "KRX"))
    assert written == expected


@pytest.mark.asyncio
async def test_extra_cost_on_a_realistic_batch() -> None:
    """One US sync chunk: 100 symbols of 10 bars.

    Before hk 7095 a batch was one executemany (one execution per row). It is now
    two (two executions per row). The client-side time is measured here; the
    database time is measured by the CI database test.
    """
    rows = _rows(100, 10)
    timings = []
    for _ in range(20):
        session = _Session()
        repo = DailyCandlesRepository(session=session)  # type: ignore[arg-type]
        started = time.perf_counter()
        await repo.upsert_rows(market=MarketKey.US, rows=rows)
        timings.append(time.perf_counter() - started)
        assert len(session.calls) == 2
        assert [len(payload) for _, payload in session.calls] == [1000, 1000]
    median_ms = sorted(timings)[len(timings) // 2] * 1000
    warnings.warn(
        f"hk7095 pure cost: 1000-row US batch, 2 statements, 2000 row executions, "
        f"client-side median {median_ms:.1f} ms",
        UserWarning,
        stacklevel=1,
    )
    # a generous ceiling: this only guards against a quadratic payload build
    assert median_ms < 500
