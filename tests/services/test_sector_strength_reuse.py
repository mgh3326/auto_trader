"""hk 8687: live sector-strength reuse and a spill-free main query."""

from __future__ import annotations

import json
import random
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.services import invest_sector_strength as iss
from app.services.candidate_scoring import provisional
from app.services.invest_sector_strength import sector_strength_at
from app.services.market_events.session_calendar import (
    regular_session_bounds,
    trading_sessions_in_range,
)

KST = ZoneInfo("Asia/Seoul")
GOLDEN = (
    Path(__file__).resolve().parents[1] / "fixtures/sector_strength_reuse/golden.json"
)
SECTORS = ("tech", "health", "finance", "energy")


def kr_sessions(count: int = 280) -> list[date]:
    return trading_sessions_in_range("kr", date(2025, 1, 1), date(2027, 1, 1))[:count]


def us_sessions(count: int = 280) -> list[date]:
    return trading_sessions_in_range("us", date(2025, 1, 1), date(2027, 1, 1))[:count]


def kr_settlement(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, 20, tzinfo=KST)


def us_settlement(day: date) -> datetime:
    return regular_session_bounds("us", day)[1]


def make_rows(market: str, *, sessions=280, ingested_at=None, sectors=SECTORS):
    days = kr_sessions(sessions) if market == "kr" else us_sessions(sessions)
    settle = kr_settlement if market == "kr" else us_settlement
    rows = []
    for sector_index, sector in enumerate(sectors):
        for member_index in range(5):
            symbol = f"{sector_index}{member_index:05d}"
            for index, session in enumerate(days):
                close = 100 * (1 + (0.0015 - sector_index * 0.0004)) ** index
                rows.append(
                    {
                        "symbol": symbol,
                        "symbol_name": f"{sector} {member_index}",
                        "sector_key": sector,
                        "sector_name": sector.title(),
                        "session_date": session,
                        "close_price": close,
                        "return_price": close * (1 + member_index * 0.0001),
                        "ingested_at": ingested_at
                        or settle(session) + timedelta(minutes=5),
                    }
                )
    return rows


def previous_sql_order(rows):
    """The row order the removed ``ORDER BY`` produced."""
    return sorted(
        rows,
        key=lambda r: (r["sector_key"], r["symbol"], -r["session_date"].toordinal()),
    )


class _Rows:
    def __init__(self, rows):
        self.rows = rows

    def scalar_one_or_none(self):
        return self.rows[0] if self.rows else None

    def scalar_one(self):
        return self.rows[0]

    def mappings(self):
        return SimpleNamespace(all=lambda: self.rows, one=lambda: self.rows[0])


def fingerprint_row(*, max_ingested=None, revision_id=1, mapping="m0"):
    return {
        "max_ingested": max_ingested,
        "revision_id": revision_id,
        "mapping": mapping,
    }


class FakeDb:
    """Answers the main query from ``rows`` and the fingerprint probe separately."""

    def __init__(self, rows=(), fingerprint=None):
        self.rows = list(rows)
        self.fingerprint = fingerprint or fingerprint_row()
        self.main_calls = []
        self.fingerprint_calls = []

    async def execute(self, statement, params=None):
        sql = str(statement)
        if "public.sector_strength_daily" in sql:
            return _Rows([])
        if "sector_fingerprint" in sql:
            self.fingerprint_calls.append((sql, params))
            return _Rows([self.fingerprint])
        self.main_calls.append((sql, params))
        return _Rows(self.rows)


@pytest.fixture(autouse=True)
def _fresh_cache():
    iss.clear_sector_strength_cache()
    yield
    iss.clear_sector_strength_cache()


# --- golden: factor values, reasons and source state are unchanged ------------


def snapshot_json(snapshot):
    return {
        "market": snapshot.market,
        "state": snapshot.state,
        "reason": snapshot.reason,
        "as_of": snapshot.as_of.isoformat() if snapshot.as_of else None,
        "event_at": snapshot.event_at.isoformat() if snapshot.event_at else None,
        "points": {
            symbol: [point.sector_key, str(point.score), point.observed_at.isoformat()]
            for symbol, point in sorted(snapshot.points.items())
        },
        "first_stored_session": snapshot.first_stored_session.isoformat()
        if snapshot.first_stored_session
        else None,
        "loaded_symbols": sorted(snapshot.loaded_symbols),
    }


def evidence_json(evidence, values):
    return {
        "evidence": {
            key: (value.isoformat() if isinstance(value, date) else value)
            for key, value in evidence.items()
            if key != "symbols"
        },
        "symbols": json.loads(json.dumps(evidence["symbols"], default=str)),
        "values": {
            symbol: {
                name: [
                    str(o.value),
                    o.event_at.isoformat(),
                    o.first_observed_at.isoformat(),
                    o.source,
                ]
                for name, o in sorted(per.items())
            }
            for symbol, per in sorted(values.items())
        },
    }


async def golden_cases():
    kr_last = kr_sessions()[-1]
    us_last = us_sessions()[-1]
    kr_rows = previous_sql_order(make_rows("kr"))
    us_rows = previous_sql_order(make_rows("us"))
    thin = previous_sql_order(make_rows("kr", sessions=60, sectors=("tech",)))
    cases = {
        "kr_after_settlement": (
            "kr",
            kr_rows,
            kr_settlement(kr_last) + timedelta(minutes=10),
        ),
        "kr_before_settlement": (
            "kr",
            kr_rows,
            kr_settlement(kr_last) - timedelta(seconds=1),
        ),
        "us_after_settlement": (
            "us",
            us_rows,
            us_settlement(us_last) + timedelta(minutes=10),
        ),
        "kr_gated": ("kr", thin, datetime(2027, 1, 1, tzinfo=UTC)),
    }
    output = {}
    for name, (market, rows, cutoff) in cases.items():
        iss.clear_sector_strength_cache() if hasattr(
            iss, "clear_sector_strength_cache"
        ) else None
        snapshot = await sector_strength_at(FakeDb(rows), market, known_at=cutoff)
        symbols = sorted({r["symbol"] for r in rows})
        values = {symbol: {} for symbol in symbols}
        evidence = await provisional._add_sector_strength(
            FakeDb(rows), market, cutoff, values
        )
        output[name] = {
            "snapshot": snapshot_json(snapshot),
            "factor": evidence_json(evidence, values),
        }
    return output


@pytest.mark.asyncio
async def test_golden_matches_the_pre_change_computation():
    expected = json.loads(GOLDEN.read_text())
    assert await golden_cases() == expected


@pytest.mark.asyncio
async def test_row_order_does_not_change_the_snapshot():
    rows = make_rows("kr")
    cutoff = kr_settlement(kr_sessions()[-1]) + timedelta(minutes=10)
    ordered = await sector_strength_at(
        FakeDb(previous_sql_order(rows)), "kr", known_at=cutoff
    )
    iss.clear_sector_strength_cache()
    shuffled_rows = rows[:]
    random.Random(8687).shuffle(shuffled_rows)
    shuffled = await sector_strength_at(FakeDb(shuffled_rows), "kr", known_at=cutoff)
    assert snapshot_json(shuffled) == snapshot_json(ordered)


@pytest.mark.parametrize("market", ["kr", "us"])
def test_main_query_has_no_outer_order_by(market):
    sql = iss._MARKET_SQL[market]
    outer = sql[sql.rindex(")") :]
    assert "ORDER BY" not in outer


# --- reuse and invalidation ---------------------------------------------------


def live_cutoff():
    return kr_settlement(kr_sessions()[-1]) + timedelta(minutes=10)


@pytest.mark.asyncio
async def test_same_inputs_reuse_the_snapshot_without_rereading_bars():
    db = FakeDb(make_rows("kr"))
    first = await sector_strength_at(db, "kr", known_at=live_cutoff())
    later = await sector_strength_at(
        db, "kr", known_at=live_cutoff() + timedelta(minutes=5)
    )

    assert later is first
    assert len(db.main_calls) == 1
    assert len(db.fingerprint_calls) == 2


@pytest.mark.asyncio
async def test_fingerprint_probe_is_bounded_and_not_the_bar_scan():
    db = FakeDb(make_rows("kr"))
    await sector_strength_at(db, "kr", known_at=live_cutoff())

    sql, params = db.fingerprint_calls[0]
    assert "LIMIT 300" not in sql
    assert "c.time >= :recent_from" in sql
    assert params["settled_through"] == kr_sessions()[-1]


@pytest.mark.asyncio
async def test_a_new_settled_session_recomputes():
    db = FakeDb(make_rows("kr"))
    last = kr_sessions(281)[-1]
    await sector_strength_at(db, "kr", known_at=live_cutoff())
    await sector_strength_at(
        db, "kr", known_at=kr_settlement(last) + timedelta(minutes=10)
    )

    assert len(db.main_calls) == 2


@pytest.mark.asyncio
async def test_a_newer_ingested_at_recomputes():
    db = FakeDb(
        make_rows("kr"),
        fingerprint_row(max_ingested=live_cutoff() - timedelta(hours=1)),
    )
    await sector_strength_at(db, "kr", known_at=live_cutoff())
    db.fingerprint = fingerprint_row(max_ingested=live_cutoff() + timedelta(minutes=1))
    await sector_strength_at(db, "kr", known_at=live_cutoff() + timedelta(minutes=2))

    assert len(db.main_calls) == 2


@pytest.mark.asyncio
async def test_a_logged_bar_revision_recomputes():
    db = FakeDb(make_rows("kr"))
    await sector_strength_at(db, "kr", known_at=live_cutoff())
    db.fingerprint = fingerprint_row(revision_id=2)
    await sector_strength_at(db, "kr", known_at=live_cutoff())

    assert len(db.main_calls) == 2


@pytest.mark.asyncio
async def test_a_sector_mapping_change_recomputes():
    db = FakeDb(make_rows("kr"))
    await sector_strength_at(db, "kr", known_at=live_cutoff())
    db.fingerprint = fingerprint_row(mapping="m1")
    await sector_strength_at(db, "kr", known_at=live_cutoff())

    assert len(db.main_calls) == 2


@pytest.mark.asyncio
async def test_a_historical_cutoff_computes_directly_and_keeps_the_cache():
    db = FakeDb(make_rows("kr"))
    live = await sector_strength_at(db, "kr", known_at=live_cutoff())
    older = live_cutoff() - timedelta(seconds=1)
    await sector_strength_at(db, "kr", known_at=older)
    assert len(db.main_calls) == 2  # the replay was not served from the cache

    again = await sector_strength_at(db, "kr", known_at=live_cutoff())
    assert again is live
    assert len(db.main_calls) == 2  # and it did not replace the live entry


@pytest.mark.asyncio
async def test_markets_do_not_share_an_entry():
    kr = FakeDb(make_rows("kr"))
    await sector_strength_at(kr, "kr", known_at=live_cutoff())
    us = FakeDb(make_rows("us"))
    await sector_strength_at(
        us, "us", known_at=us_settlement(us_sessions()[-1]) + timedelta(minutes=10)
    )

    assert len(us.main_calls) == 1


@pytest.mark.asyncio
async def test_an_entry_expires_after_the_reuse_window(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(iss.time, "monotonic", lambda: clock[0])
    db = FakeDb(make_rows("kr"))
    await sector_strength_at(db, "kr", known_at=live_cutoff())
    clock[0] += iss._REUSE_MAX_AGE_SECONDS - 1
    await sector_strength_at(db, "kr", known_at=live_cutoff())
    assert len(db.main_calls) == 1
    clock[0] += 2
    await sector_strength_at(db, "kr", known_at=live_cutoff())
    assert len(db.main_calls) == 2


@pytest.mark.asyncio
async def test_a_failed_read_is_not_cached():
    class Boom(FakeDb):
        async def execute(self, statement, params=None):
            if "sector_fingerprint" not in str(
                statement
            ) and "sector_strength_daily" not in str(statement):
                raise RuntimeError("db down")
            return await super().execute(statement, params)

    with pytest.raises(RuntimeError):
        await sector_strength_at(Boom(), "kr", known_at=live_cutoff())
    db = FakeDb(make_rows("kr"))
    snapshot = await sector_strength_at(db, "kr", known_at=live_cutoff())

    assert snapshot.state == "ready"
    assert len(db.main_calls) == 1


class DailyDb(FakeDb):
    """Store the actual JSON bind values and enforce the readers' boundaries."""

    def __init__(self, rows, cutoff):
        super().__init__(rows)
        self.clock = cutoff
        self.daily = {}
        self.publications = []

    async def execute(self, statement, params=None):
        sql = str(statement)
        if sql.startswith("SET TRANSACTION") or sql == iss._LOCK_DAILY_SQL:
            return _Rows([])
        if sql == "SHOW transaction_read_only":
            return _Rows(["on"])
        if sql == "SELECT clock_timestamp()":
            return _Rows([self.clock])
        if sql == iss._CURRENT_FINGERPRINT_SQL:
            fingerprints = [
                key[2]
                for key, _ in self.publications
                if key[:2] == (params["market"], params["session_date"])
            ]
            return _Rows(fingerprints[-1:])
        if sql in (
            iss._DAILY_EXISTS_SQL,
            iss._INSERT_DAILY_SQL,
            iss._PUBLISH_DAILY_SQL,
        ):
            key = (params["market"], params["session_date"], params["fingerprint"])
            if sql == iss._DAILY_EXISTS_SQL:
                return _Rows([key in self.daily])
            if sql == iss._INSERT_DAILY_SQL:
                assert key not in self.daily
                self.daily[key] = (
                    json.loads(params["view"]),
                    json.loads(params["snapshot"]),
                )
            else:
                assert key in self.daily
                self.publications.append((key, self.clock))
            return _Rows([])
        if sql == iss._PIT_DAILY_SQL or sql == iss._LATEST_DAILY_SQL:
            candidates = [
                (
                    (key[1], stamp, index),
                    self.daily[key][int(sql == iss._PIT_DAILY_SQL)],
                )
                for index, (key, stamp) in enumerate(self.publications)
                if key[0] == params["market"]
                and (
                    sql == iss._LATEST_DAILY_SQL
                    or (
                        key[1] <= params["settled_through"]
                        and stamp < params["known_at"]
                    )
                )
            ]
            return _Rows([max(candidates)[1]] if candidates else [])
        return await super().execute(statement, params)


@pytest.mark.asyncio
async def test_daily_publication_matches_live_kr_and_us_and_skips_duplicate_publication():
    kr = DailyDb(make_rows("kr"), live_cutoff())
    us = DailyDb(
        make_rows("us"), us_settlement(us_sessions()[-1]) + timedelta(minutes=10)
    )
    for db, market, day in (
        (kr, "kr", kr_sessions()[-1]),
        (us, "us", us_sessions()[-1]),
    ):
        expected_pit = await iss._compute(FakeDb(db.rows), market, db.clock, day)
        expected_view = iss._build_market(market, db.rows)
        assert await iss.store_sector_strength_daily(db, market) == day
        assert await iss.store_sector_strength_daily(db, market) is None
        assert (
            await iss.sector_strength_at(
                db, market, known_at=db.clock + timedelta(seconds=1)
            )
            == expected_pit
        )
        assert len(db.main_calls) == 2
        assert len(db.daily) == len(db.publications) == 1
        stored_view = await iss._read_daily(db, market)
        assert iss.SectorStrengthMarket.model_validate(stored_view) == expected_view

    kr.daily.update(us.daily)
    kr.publications.extend(us.publications)
    result = await iss.build_sector_strength(kr)
    assert result.markets == [
        iss._build_market("kr", kr.rows),
        iss._build_market("us", us.rows),
    ]
    assert len(kr.main_calls) == 2


@pytest.mark.asyncio
async def test_daily_pit_excludes_equal_cutoff_and_selects_previous_fingerprint():
    db = DailyDb(make_rows("kr"), live_cutoff())
    day = kr_sessions()[-1]
    assert await iss.store_sector_strength_daily(db, "kr") == day
    await iss.sector_strength_at(db, "kr", known_at=db.clock)
    assert len(db.main_calls) == 2  # computed_at == cutoff falls back
    db.clock += timedelta(minutes=5)
    db.fingerprint = fingerprint_row(revision_id=2)
    for row in db.rows:
        if row["symbol"] == "000000" and row["session_date"] == day:
            row["ingested_at"] = db.clock - timedelta(minutes=1)
    assert await iss.store_sector_strength_daily(db, "kr") == day
    old = await iss.sector_strength_at(db, "kr", known_at=db.clock)
    new = await iss.sector_strength_at(
        db, "kr", known_at=db.clock + timedelta(seconds=1)
    )
    assert old.points["000000"].observed_at < new.points["000000"].observed_at
    assert len(db.main_calls) == 3


@pytest.mark.asyncio
async def test_daily_old_anchor_first_insert_publishes_new_inputs():
    rows = make_rows("kr")
    anchor = kr_sessions()[-22]
    missing = next(
        row
        for row in rows
        if row["symbol"] == "000000" and row["session_date"] == anchor
    )
    rows.remove(missing)
    db = DailyDb(rows, live_cutoff())
    assert await iss.store_sector_strength_daily(db, "kr") == kr_sessions()[-1]
    db.clock += timedelta(minutes=5)
    db.rows.append({**missing, "ingested_at": db.clock - timedelta(seconds=1)})
    assert await iss.store_sector_strength_daily(db, "kr") == kr_sessions()[-1]
    expected = await iss._compute(FakeDb(db.rows), "kr", db.clock, kr_sessions()[-1])
    assert (
        await iss.sector_strength_at(db, "kr", known_at=db.clock + timedelta(seconds=1))
        == expected
    )


@pytest.mark.asyncio
async def test_daily_republishes_restored_mapping_without_losing_pit_generation():
    rows = make_rows("kr")
    db = DailyDb(rows, live_cutoff())
    day = kr_sessions()[-1]
    assert await iss.store_sector_strength_daily(db, "kr") == day
    original = await iss._read_daily(db, "kr")
    db.clock += timedelta(minutes=5)
    db.rows = [row for row in rows if row["symbol"] != "000000"]
    db.fingerprint = fingerprint_row(mapping="changed")
    assert await iss.store_sector_strength_daily(db, "kr") == day
    middle_cutoff = db.clock + timedelta(seconds=1)
    assert await iss._read_daily(db, "kr") != original
    db.clock += timedelta(minutes=5)
    db.rows = rows
    db.fingerprint = fingerprint_row()
    assert await iss.store_sector_strength_daily(db, "kr") == day
    assert await iss._read_daily(db, "kr") == original
    middle = await iss.sector_strength_at(db, "kr", known_at=middle_cutoff)
    latest = await iss.sector_strength_at(
        db, "kr", known_at=db.clock + timedelta(seconds=1)
    )
    assert "000000" not in middle.loaded_symbols
    assert "000000" in latest.loaded_symbols
    assert len(db.daily) == 2


@pytest.mark.asyncio
async def test_daily_market_lock_precedes_capture_of_source_inputs():
    class LockedDb(DailyDb):
        locked = False
        read_committed = False

        async def execute(self, statement, params=None):
            sql = str(statement)
            if sql == "SET TRANSACTION ISOLATION LEVEL READ COMMITTED":
                self.read_committed = True
            if "pg_advisory_xact_lock" in sql:
                assert self.read_committed
                assert params == {"market": "kr"}
                self.locked = True
                return _Rows([])
            if sql == "SELECT clock_timestamp()":
                assert self.locked
            return await super().execute(statement, params)

    db = LockedDb(make_rows("kr"), live_cutoff())
    assert await iss.store_sector_strength_daily(db, "kr") == kr_sessions()[-1]
