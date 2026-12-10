"""hk 8655: thinning old US snapshot rows keeps what the movers readers return.

The retention SQL runs for real on SQLite (``split_part`` registered, window
functions and ``NULLS LAST`` are standard). The readers' own SQL is Postgres only,
so their per-group facts are replicated in Python here; the real readers are
compared before/after in ``test_retention_db.py`` (CI database).
"""

from __future__ import annotations

import datetime as dt
import random
import sqlite3
from collections import defaultdict
from typing import Any

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.pool import StaticPool

from app.services.invest_momentum_events import retention

pytestmark = pytest.mark.unit

TABLE = "invest_momentum_event_snapshots"
OLD_DAYS = (dt.date(2026, 11, 17), dt.date(2026, 11, 18))
RECENT_DAY = dt.date(2026, 12, 8)
KR_DAY = dt.date(2026, 11, 17)
CUTOFF = dt.date(2026, 12, 3)

sqlite3.register_adapter(dt.date, lambda d: d.isoformat())
sqlite3.register_adapter(dt.datetime, lambda d: d.isoformat())


def _split_part(value: str | None, sep: str, index: int) -> str:
    if value is None:
        return ""
    parts = value.split(sep)
    return parts[index - 1] if 0 < index <= len(parts) else ""


@pytest.fixture
def engine():
    eng = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )

    @event.listens_for(eng, "connect")
    def _register(dbapi_connection, _record):  # type: ignore[no-untyped-def]
        dbapi_connection.create_function("split_part", 3, _split_part)

    with eng.begin() as conn:
        conn.execute(
            text(
                f"""CREATE TABLE {TABLE} (
                id INTEGER PRIMARY KEY, market TEXT, trading_date TEXT,
                snapshot_at TEXT, first_received_at TEXT, source TEXT, surface TEXT,
                trade_type TEXT, market_type TEXT, order_type TEXT, rank INTEGER,
                symbol TEXT, change_rate TEXT, trade_value TEXT, asset_type TEXT)"""
            )
        )
    yield eng
    eng.dispose()


class _SyncSession:
    """The slice of ``AsyncSession`` the retention code uses, over a sync connection."""

    def __init__(self, engine) -> None:
        self._conn = engine.connect()

    async def __aenter__(self) -> _SyncSession:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self._conn.close()

    async def execute(self, statement: Any, params: dict[str, Any] | None = None):
        return self._conn.execute(statement, params or {})

    async def commit(self) -> None:
        self._conn.commit()

    async def rollback(self) -> None:
        self._conn.rollback()


def _factory(engine):
    return lambda: _SyncSession(engine)


SOURCES = ("alpaca_screener", "kis_overseas_ranking", "toss_rankings")
SESSIONS = ("us_pre", "us_regular", "us_post")
SIDES = ("up", "down", "active")


def _seed_us_day(conn, day: dt.date, rng: random.Random, start_id: int) -> int:
    """Many 5-minute runs; the best rank and a late first receipt are not on run 0."""
    next_id = start_id
    symbols = ["NVDA", "DELL", "URBN", "SOXL", "ZZZZ"]
    base = dt.datetime.combine(day, dt.time(13, 0))
    for run in range(24):
        snapshot_at = base + dt.timedelta(minutes=5 * run)
        for source in SOURCES:
            lag = dt.timedelta(seconds=rng.randint(1, 40) + SOURCES.index(source))
            for session in SESSIONS[:2]:
                for side in SIDES:
                    for symbol in rng.sample(symbols, 3):
                        order_type = (
                            "excluded" if (symbol == "ZZZZ" and run % 7 == 0) else side
                        )
                        conn.execute(
                            text(
                                f"""INSERT INTO {TABLE} (id, market, trading_date,
                                snapshot_at, first_received_at, source, surface,
                                trade_type, market_type, order_type, rank, symbol,
                                change_rate, trade_value, asset_type)
                                VALUES (:id, 'us', :d, :sa, :fr, :src, :surface, 'US',
                                :mt, :ot, :rank, :sym, :cr, :tv, 'common_stock')"""
                            ),
                            {
                                "id": next_id,
                                "d": day,
                                "sa": snapshot_at,
                                "fr": snapshot_at + lag,
                                "src": source,
                                "surface": f"us:{source}:{session}:{side}",
                                "mt": "US"
                                if source != "kis_overseas_ranking"
                                else "NAS",
                                "ot": order_type,
                                "rank": rng.randint(1, 30),
                                "sym": symbol,
                                "cr": str(rng.randint(-900, 900) / 100),
                                "tv": str(rng.randint(1, 10**6)),
                            },
                        )
                        next_id += 1
    return next_id


def _seed_other(
    conn, day: dt.date, market: str, rng: random.Random, start_id: int
) -> int:
    next_id = start_id
    for run in range(10):
        for symbol in ("AAA", "BBB", "CCC"):
            conn.execute(
                text(
                    f"""INSERT INTO {TABLE} (id, market, trading_date, snapshot_at,
                    first_received_at, source, surface, trade_type, market_type,
                    order_type, rank, symbol, change_rate, trade_value, asset_type)
                    VALUES (:id, :m, :d, :sa, :sa, 'naver_stock', 'domestic_market_stock_default',
                    'KRX', 'ALL', 'up', :rank, :sym, '1', '1', NULL)"""
                ),
                {
                    "id": next_id,
                    "m": market,
                    "d": day,
                    "sa": dt.datetime.combine(day, dt.time(0, run)),
                    "rank": rng.randint(1, 20),
                    "sym": symbol,
                },
            )
            next_id += 1
    return next_id


@pytest.fixture
def seeded(engine):
    rng = random.Random(8655)
    with engine.begin() as conn:
        next_id = 1
        for day in OLD_DAYS:
            next_id = _seed_us_day(conn, day, rng, next_id)
        next_id = _seed_us_day(conn, RECENT_DAY, rng, next_id)
        _seed_other(conn, KR_DAY, "kr", rng, next_id)
    return engine


def _rows(engine, where: str = "1=1") -> list[dict[str, Any]]:
    with engine.connect() as conn:
        result = conn.execute(text(f"SELECT * FROM {TABLE} WHERE {where} ORDER BY id"))
        return [dict(r._mapping) for r in result]


# -- Python replicas of what the readers aggregate ---------------------------------


def _session_of(row: dict[str, Any]) -> str:
    return _split_part(row["surface"], ":", 3)


def first_captures(rows: list[dict[str, Any]], day: str) -> dict[str, tuple]:
    """``first_captures``: the first row per symbol of one day."""
    out: dict[str, tuple] = {}
    for row in sorted(
        (r for r in rows if r["trading_date"] == day),
        key=lambda r: (
            r["snapshot_at"],
            r["rank"],
            r["order_type"],
            r["trade_type"] is None,
            r["trade_type"] or "",
            r["market_type"] is None,
            r["market_type"] or "",
        ),
    ):
        out.setdefault(
            row["symbol"],
            (
                row["snapshot_at"],
                row["surface"],
                row["rank"],
                row["change_rate"],
                row["trade_value"],
            ),
        )
    return out


def mover_causes(rows: list[dict[str, Any]], day: str) -> dict[tuple, tuple]:
    """``us_mover_causes``: one aggregate per (symbol, session, side)."""
    groups: dict[tuple, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        if r["trading_date"] == day and r["order_type"] != "excluded":
            groups[(r["symbol"], _session_of(r), r["order_type"])].append(r)
    out: dict[tuple, tuple] = {}
    for key, members in groups.items():
        ordered = sorted(members, key=lambda r: (r["first_received_at"], r["rank"]))
        first = ordered[0]
        out[key] = (
            first["first_received_at"],
            min(m["rank"] for m in members),
            tuple(sorted({m["source"] for m in members})),
            first["change_rate"],
            first["trade_value"],
            first["asset_type"],
        )
    return out


def session_observation(rows: list[dict[str, Any]], day: str) -> list[str]:
    """Mover order of ``session_observation``: ``min(rank), min(snapshot_at), symbol``."""
    stats: dict[str, tuple[int, str]] = {}
    for r in rows:
        if r["trading_date"] == day and r["order_type"] != "excluded":
            rank, at = stats.get(r["symbol"], (10**9, "9"))
            stats[r["symbol"]] = (min(rank, r["rank"]), min(at, r["snapshot_at"]))
    return [s for s, _ in sorted(stats.items(), key=lambda kv: (kv[1], kv[0]))]


def distinct_symbols(rows: list[dict[str, Any]], day: str) -> set[str]:
    return {r["symbol"] for r in rows if r["trading_date"] == day}


async def _commit(engine):
    return await retention.run_retention(
        _factory(engine), cutoff=CUTOFF, commit=True, table=TABLE
    )


@pytest.mark.asyncio
async def test_retention_keeps_every_reader_output_identical(seeded) -> None:
    before = _rows(seeded)
    report = await _commit(seeded)
    after = _rows(seeded)
    assert report["rows_deleted"] > 0
    assert len(after) < len(before)
    for day in OLD_DAYS:
        key = day.isoformat()
        assert first_captures(after, key) == first_captures(before, key)
        assert mover_causes(after, key) == mover_causes(before, key)
        assert session_observation(after, key) == session_observation(before, key)
        assert distinct_symbols(after, key) == distinct_symbols(before, key)


@pytest.mark.asyncio
async def test_retention_leaves_recent_days_and_kr_rows_untouched(seeded) -> None:
    keep = f"trading_date = '{RECENT_DAY.isoformat()}' OR market = 'kr'"
    before = _rows(seeded, keep)
    await _commit(seeded)
    assert _rows(seeded, keep) == before
    # A US row exactly at the cutoff is kept too: only earlier days are thinned.
    assert all(
        d["trading_date"] < CUTOFF.isoformat() for d in (await _preview_days(seeded))
    )


async def _preview_days(engine) -> list[dict[str, Any]]:
    report = await retention.run_retention(
        _factory(engine), cutoff=CUTOFF, commit=False, table=TABLE
    )
    return report["days"]


@pytest.mark.asyncio
async def test_preview_deletes_nothing_and_matches_a_later_commit(seeded) -> None:
    before = _rows(seeded)
    preview = await retention.run_retention(
        _factory(seeded), cutoff=CUTOFF, commit=False, table=TABLE
    )
    assert preview["mode"] == "preview"
    assert _rows(seeded) == before
    committed = await _commit(seeded)
    assert committed["rows_deleted"] == preview["rows_deletable"]
    assert [d["trading_date"] for d in committed["days"]] == [
        d.isoformat() for d in OLD_DAYS
    ]


@pytest.mark.asyncio
async def test_a_second_run_deletes_nothing(seeded) -> None:
    await _commit(seeded)
    once = _rows(seeded)
    again = await _commit(seeded)
    assert again["rows_deleted"] == 0
    assert _rows(seeded) == once


@pytest.mark.asyncio
async def test_first_row_per_group_survives_and_kept_set_is_small(seeded) -> None:
    before = _rows(seeded, f"trading_date = '{OLD_DAYS[0].isoformat()}'")
    await _commit(seeded)
    after = _rows(seeded, f"trading_date = '{OLD_DAYS[0].isoformat()}'")
    first_per_group: dict[tuple, dict[str, Any]] = {}
    for r in sorted(before, key=lambda r: (r["snapshot_at"], r["rank"])):
        first_per_group.setdefault((r["symbol"], _session_of(r), r["order_type"]), r)
    kept_ids = {r["id"] for r in after}
    assert {r["id"] for r in first_per_group.values()} <= kept_ids
    assert len(after) < len(before) * 0.4


@pytest.mark.asyncio
async def test_keeping_only_the_first_row_would_change_a_reader(seeded) -> None:
    """The reason the kept set is wider than one row per group."""
    before = _rows(seeded, f"trading_date = '{OLD_DAYS[0].isoformat()}'")
    first_only: dict[tuple, dict[str, Any]] = {}
    for r in sorted(before, key=lambda r: (r["snapshot_at"], r["rank"])):
        first_only.setdefault((r["symbol"], _session_of(r), r["order_type"]), r)
    day = OLD_DAYS[0].isoformat()
    assert mover_causes(list(first_only.values()), day) != mover_causes(before, day)


@pytest.mark.parametrize("keep_days", [0, 1, 6])
def test_keep_days_below_the_scoring_window_is_refused(keep_days: int) -> None:
    with pytest.raises(ValueError):
        retention.retention_cutoff(dt.date(2026, 12, 10), keep_days)


def test_cutoff_is_keep_days_before_today() -> None:
    assert retention.retention_cutoff(dt.date(2026, 12, 10), 7) == dt.date(2026, 12, 3)


def test_the_delete_only_names_us_rows_of_one_day() -> None:
    sql = retention.delete_day_sql()
    assert "market = 'us'" in sql and "trading_date = :day" in sql
    assert "raw_payload" not in sql
