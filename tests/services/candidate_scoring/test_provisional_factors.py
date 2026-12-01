"""hk 7856: provisional scoring factors at half weight with point-in-time reads."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.exc import ProgrammingError

from app.services.candidate_scoring import provisional
from app.services.candidate_scoring.policy import load_policy
from app.services.candidate_scoring.ranking import (
    Candidate,
    Observation,
    rank_candidates,
)
from app.services.candidate_scoring.runs import build_payload
from app.services.invest_sector_strength import sector_strength_at
from app.services.market_events.session_calendar import trading_sessions_in_range

KST = ZoneInfo("Asia/Seoul")
CONFIG = Path(__file__).resolve().parents[3] / "config/candidate_scoring_v1.toml"
CUTOFF = datetime(2026, 11, 30, 5, tzinfo=UTC)  # 14:00 KST
DAY = CUTOFF.astimezone(KST).date()
PRICE_FACTORS = ("momentum", "distance_to_support", "rsi", "volatility", "turnover")


def kst(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=KST)


def priced(value: int) -> dict[str, Observation]:
    known = CUTOFF - timedelta(hours=1)
    return {
        name: Observation(Decimal(value), known, known, "fixture")
        for name in PRICE_FACTORS
    }


# --- policy ---------------------------------------------------------------


def test_v5_policy_loads_with_provisional_weights_halved():
    policy = load_policy()

    assert policy.version == "v5"
    assert policy.factor_validation["momentum"] == "validated"
    assert policy.factor_validation["rsi_5m"] == "provisional"
    assert policy.provisional_factors == {
        "rsi_5m",
        "sector_strength",
        "toss_ai_direction",
        "intraday_investor_flow",
    }
    assert policy.factors["buy"]["rsi_5m"].weight == Decimal("0.5")
    assert policy.factors["sell"]["rsi_5m"].weight == Decimal("0.5")
    assert policy.factors["buy"]["momentum"].weight == Decimal("1")


def test_provisional_weight_reaches_the_score(tmp_path):
    config = tmp_path / "policy.toml"
    config.write_text(
        """
version = "test"
minimum_rank_readiness = "0"
provisional_weight = "0.5"
[horizons]
kr = [1]
us = [1]
upbit = [1]
binance = [1]
[cost_bps]
kr = "0"
us = "0"
upbit = "0"
binance = "0"
[cash_raising]
order_factor = "base"
[factors]
base = ["1", 1, 1]
half = { weight = "1", buy = 1, sell = 1, validation_state = "provisional" }
"""
    )
    policy = load_policy(config)
    known = CUTOFF - timedelta(hours=1)

    def observation(value: str) -> Observation:
        return Observation(Decimal(value), known, known, "fixture")

    # Percentiles across two values are 0 and 1.
    results = rank_candidates(
        [
            Candidate("A", {"base": observation("2"), "half": observation("1")}),
            Candidate("B", {"base": observation("1"), "half": observation("2")}),
        ],
        CUTOFF,
        policy.factors["buy"],
    )
    score = {row.symbol: row.score for row in results}
    # 1.0 * 1 + 0.5 * 0 over 1.5, and its mirror. At full weight both tie.
    assert str(score["A"]) == "2/3"
    assert str(score["B"]) == "1/3"


def test_policy_rejects_unknown_validation_state(tmp_path):
    broken = tmp_path / "policy.toml"
    broken.write_text(
        CONFIG.read_text().replace(
            'validation_state = "provisional" }', 'validation_state = "draft" }'
        )
    )
    with pytest.raises(ValueError, match="validation state"):
        load_policy(broken)


def test_policy_rejects_provisional_weight_outside_unit_interval(tmp_path):
    broken = tmp_path / "policy.toml"
    broken.write_text(
        CONFIG.read_text().replace(
            'provisional_weight = "0.5"', 'provisional_weight = "1"'
        )
    )
    with pytest.raises(ValueError, match="provisional factor weight"):
        load_policy(broken)


# --- applicability and stored evidence ------------------------------------


def test_declared_slots_are_never_read_and_never_zero():
    payload = build_payload(
        {
            "buy": [
                Candidate("000660", priced(2)),
                Candidate("000270", priced(1)),
            ]
        },
        CUTOFF,
        "kr",
        load_policy(),
    )
    row = payload["buy"][0]

    validation = payload["factor_validation"]
    for name in ("toss_ai_direction", "intraday_investor_flow"):
        assert validation[name]["validation_state"] == "provisional"
        assert validation[name]["source_state"] == "not_collected"
        assert validation[name]["first_stored_session"] is None
        factor = row["factors"][name]
        assert factor["observation"] is None
        assert factor["percentile"] is None
        assert factor["reason"] == "missing"
    # The uncollected slots do not gate ranking: five validated price factors
    # still reach the 0.5 readiness floor.
    assert row["rank"] is not None
    assert row["data_readiness"] == 0.5


def test_provisional_factors_do_not_change_the_readiness_denominator():
    policy = load_policy()
    payload = build_payload(
        {"buy": [Candidate("000660", priced(2))]}, CUTOFF, "kr", policy
    )
    row = payload["buy"][0]

    assert policy.factors["buy"]["sector_strength"].weight == Decimal("0.5")
    assert row["data_readiness"] == 5 / 10


def test_factor_validation_records_source_and_first_stored_session():
    sources = {
        "rsi_5m": {
            "source": provisional.RSI_5M_SOURCE,
            "source_state": "wired",
            "first_stored_session": date(2026, 11, 28),
            "first_stored_session_reason": None,
        }
    }
    payload = build_payload(
        {"buy": [Candidate("000660", priced(2))]},
        CUTOFF,
        "kr",
        load_policy(),
        None,
        sources,
    )
    entry = payload["factor_validation"]["rsi_5m"]

    assert entry == {
        "validation_state": "provisional",
        "source": "research.kr_rsi_5m",
        "source_state": "wired",
        "first_stored_session": "2026-11-28",
        "first_stored_session_reason": None,
    }
    assert payload["factor_validation"]["sector_strength"]["source_state"] == (
        "not_applicable"
    )
    assert payload["factor_validation"]["momentum"]["source_state"] == "not_tracked"


def test_rsi_5m_is_not_applicable_outside_kr():
    assert "rsi_5m" in provisional.inapplicable_factors("us")
    assert "sector_strength" in provisional.inapplicable_factors("upbit")
    assert "toss_ai_direction" in provisional.inapplicable_factors("kr")
    assert provisional.inapplicable_factors("kr") == {
        "toss_ai_direction",
        "intraday_investor_flow",
    }


# --- rsi_5m point in time --------------------------------------------------


def rsi_row(symbol="000660", *, start=None, rsi=62.5, received=None, venue="KRX"):
    return {
        "symbol": symbol,
        "venue": venue,
        "bucket_start": start if start is not None else kst(DAY, 13, 55),
        "rsi": rsi,
        "first_received_at": received
        if received is not None
        else CUTOFF - timedelta(seconds=1),
    }


def test_rsi_5m_keeps_only_admissible_buckets():
    previous = DAY - timedelta(days=1)
    rows = [
        rsi_row(received=CUTOFF),  # stored at the cutoff, not before it
        rsi_row(rsi=None),  # no value
        rsi_row(start=kst(previous, 14, 55)),  # another session day
        rsi_row(received=kst(DAY, 13, 50)),  # received before its own bucket
        rsi_row(rsi=150),  # outside 0..100
        rsi_row(start=kst(DAY, 13, 55), rsi=62.5),  # the admissible bucket
        rsi_row(start=kst(DAY, 13, 50), rsi=10),  # older bucket, same symbol
        rsi_row(
            start=kst(DAY, 13, 55), rsi=10, venue="NTX"
        ),  # same bucket, other venue
        rsi_row("000270", start=kst(DAY, 13, 50), rsi=41, venue="NTX"),
    ]
    observations = provisional.rsi_5m_observations(rows, CUTOFF)

    assert set(observations) == {"000660", "000270"}
    kept = observations["000660"]
    assert kept.value == Decimal("62.5")
    assert kept.source == "kr_rsi_5m:KRX"
    assert kept.event_at == kst(DAY, 13, 55)
    assert kept.first_observed_at == CUTOFF - timedelta(seconds=1)
    assert kept.unavailable_reason(CUTOFF) is None
    assert observations["000270"].source == "kr_rsi_5m:NTX"


def test_rsi_5m_bucket_at_or_after_the_cutoff_is_dropped():
    rows = [rsi_row(start=CUTOFF, received=CUTOFF - timedelta(seconds=1))]
    assert provisional.rsi_5m_observations(rows, CUTOFF) == {}


class _Rows:
    def __init__(self, rows):
        self.rows = rows

    def mappings(self):
        return SimpleNamespace(all=lambda: self.rows)


class _Scalar:
    def __init__(self, value):
        self.value = value

    def scalar(self):
        return self.value


class _Nested:
    async def __aenter__(self):
        return None

    async def __aexit__(self, *exception):
        return False


class _RaisingNested(_Nested):
    def __init__(self, error):
        self.error = error

    async def __aenter__(self):
        raise self.error


class _AbsentTable(Exception):
    sqlstate = "42P01"


class FakeDb:
    def __init__(self, *results, error=None):
        self.results = list(results)
        self.error = error
        self.calls = 0

    def begin_nested(self):
        return _RaisingNested(self.error) if self.error else _Nested()

    async def execute(self, statement, params=None):
        self.calls += 1
        return self.results.pop(0)


@pytest.mark.asyncio
async def test_rsi_5m_reader_attaches_values_and_first_session():
    db = FakeDb(_Rows([rsi_row()]), _Scalar(date(2026, 11, 27)))
    values = {"000660": {}}

    evidence = await provisional._add_rsi_5m(db, CUTOFF, values)

    assert values["000660"]["rsi_5m"].value == Decimal("62.5")
    assert evidence["source_state"] == "wired"
    assert evidence["first_stored_session"] == date(2026, 11, 27)
    assert evidence["covered_symbols"] == 1


@pytest.mark.asyncio
async def test_absent_rsi_5m_table_is_not_collected_not_an_error():
    db = FakeDb(error=ProgrammingError("select", {}, _AbsentTable()))
    values = {"000660": {}}

    evidence = await provisional._add_rsi_5m(db, CUTOFF, values)

    assert values["000660"] == {}
    assert evidence["source_state"] == "not_collected"
    assert evidence["first_stored_session_reason"] == "source_not_collected"
    assert evidence["source_reason"] == "source_table_absent"


@pytest.mark.asyncio
async def test_other_database_errors_are_not_swallowed():
    error = ProgrammingError("select", {}, _AbsentTable())
    error.orig.sqlstate = "42703"
    db = FakeDb(error=error)

    with pytest.raises(ProgrammingError):
        await provisional._add_rsi_5m(db, CUTOFF, {"000660": {}})


@pytest.mark.asyncio
async def test_no_candidates_reads_no_source():
    db = FakeDb()

    assert await provisional.add_provisional_factors(db, "kr", CUTOFF, {}) == {}
    assert db.calls == 0


@pytest.mark.asyncio
async def test_crypto_markets_read_no_provisional_source():
    db = FakeDb()

    assert (
        await provisional.add_provisional_factors(db, "upbit", CUTOFF, {"KRW-BTC": {}})
        == {}
    )
    assert db.calls == 0


# --- sector strength point in time ----------------------------------------


def settlement(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, 20, tzinfo=KST)


def kr_sessions(count: int = 280) -> list[date]:
    return trading_sessions_in_range("kr", date(2025, 1, 1), date(2027, 1, 1))[:count]


def sector_rows(*, sessions=280, ingested_at=None):
    days = kr_sessions(sessions)
    rows = []
    for sector_index, sector in enumerate(("tech", "health", "finance", "energy")):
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
                        "return_price": close,
                        "ingested_at": ingested_at
                        or settlement(session) + timedelta(minutes=5),
                    }
                )
    return rows


@pytest.mark.asyncio
async def test_sector_strength_snapshot_is_point_in_time():
    rows = sector_rows()
    as_of = kr_sessions()[-1]
    cutoff = settlement(as_of) + timedelta(minutes=10)

    snapshot = await sector_strength_at(FakeDb(_Rows(rows)), "kr", known_at=cutoff)

    assert snapshot.state == "ready"
    assert snapshot.as_of == as_of
    assert snapshot.event_at == settlement(as_of)
    assert snapshot.first_stored_session == rows[0]["session_date"]
    assert {point.sector_key for point in snapshot.points.values()} == {
        "tech",
        "health",
        "finance",
        "energy",
    }
    assert set(snapshot.points) == {row["symbol"] for row in rows}
    for point in snapshot.points.values():
        assert 0 <= point.score <= 100
        assert point.observed_at < cutoff


@pytest.mark.asyncio
async def test_sector_strength_drops_a_session_that_had_not_settled():
    rows = sector_rows()
    as_of = kr_sessions()[-1]
    cutoff = settlement(as_of) - timedelta(seconds=1)

    snapshot = await sector_strength_at(FakeDb(_Rows(rows)), "kr", known_at=cutoff)

    assert snapshot.as_of is not None and snapshot.as_of < as_of
    assert snapshot.event_at is not None and snapshot.event_at < cutoff


@pytest.mark.asyncio
async def test_sector_strength_without_stored_history_yields_no_points():
    rows = sector_rows(ingested_at=CUTOFF)

    snapshot = await sector_strength_at(FakeDb(_Rows(rows)), "kr", known_at=CUTOFF)

    assert snapshot.state != "ready"
    assert snapshot.points == {}
    assert snapshot.event_at is None


@pytest.mark.asyncio
async def test_sector_strength_market_gate_withholds_scores():
    rows = []
    for session in kr_sessions(60):
        rows.append(
            {
                "symbol": "000001",
                "symbol_name": "only",
                "sector_key": "tech",
                "sector_name": "Tech",
                "session_date": session,
                "close_price": 1.0,
                "return_price": 1.0,
                "ingested_at": settlement(session) + timedelta(minutes=5),
            }
        )

    snapshot = await sector_strength_at(
        FakeDb(_Rows(rows)), "kr", known_at=datetime(2027, 1, 1, tzinfo=UTC)
    )

    assert snapshot.state == "insufficient_sector_coverage"
    assert snapshot.points == {}


@pytest.mark.asyncio
async def test_gated_sector_market_reports_unavailable_source():
    rows = [
        {
            "symbol": "000001",
            "symbol_name": "only",
            "sector_key": "tech",
            "sector_name": "Tech",
            "session_date": session,
            "close_price": 1.0,
            "return_price": 1.0,
            "ingested_at": settlement(session) + timedelta(minutes=5),
        }
        for session in kr_sessions(60)
    ]
    values = {"000001": {}}

    evidence = await provisional._add_sector_strength(
        FakeDb(_Rows(rows)), "kr", datetime(2027, 1, 1, tzinfo=UTC), values
    )

    assert values == {"000001": {}}
    assert evidence["source_state"] == "unavailable"
    assert evidence["source_reason"] == "not_enough_mapped_sectors"


@pytest.mark.asyncio
async def test_sector_strength_rejects_a_timezone_free_cutoff():
    with pytest.raises(ValueError, match="timezone"):
        await sector_strength_at(FakeDb(), "kr", known_at=datetime(2026, 11, 30))
