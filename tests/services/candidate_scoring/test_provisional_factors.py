"""hk 7856: provisional scoring factors at half weight with point-in-time reads."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from app.services.candidate_scoring import inputs, provisional
from app.services.candidate_scoring.policy import load_policy
from app.services.candidate_scoring.ranking import (
    Candidate,
    Observation,
    rank_candidates,
)
from app.services.candidate_scoring.runs import build_payload
from app.services.invest_sector_strength import (
    _settled_through,
    clear_sector_strength_cache,
    sector_strength_at,
)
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


def test_policy_loads_with_provisional_weights_halved():
    policy = load_policy()

    assert policy.version == "v7"
    assert policy.factor_validation["momentum"] == "validated"
    assert policy.factor_validation["rsi_5m"] == "provisional"
    assert policy.provisional_factors == {
        "rsi_5m",
        "sector_strength",
        "event_direction",
        "intraday_move",
        "intraday_investor_flow",
        "chart_pattern",
    }
    assert policy.factor_validation["event_direction"] == "provisional"
    assert policy.factors["buy"]["event_direction"].weight == Decimal("0.5")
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


def test_intraday_move_flips_the_rank_at_half_weight():
    # Two symbols identical on every validated price factor: the only difference
    # is the intraday move, so the provisional factor decides the rank.
    policy = load_policy()
    known = CUTOFF - timedelta(hours=1)

    def candidate(symbol: str, move: str) -> Candidate:
        return Candidate(
            symbol,
            {
                **priced(1),
                "intraday_move": Observation(
                    Decimal(move), known, known, "intraday_move:KRX"
                ),
            },
        )

    payload = build_payload(
        {"buy": [candidate("000660", "0.02"), candidate("000270", "-0.02")]},
        CUTOFF,
        "kr",
        policy,
    )

    rows = {row["symbol"]: row for row in payload["buy"]}
    up, down = rows["000660"], rows["000270"]
    assert (up["rank"], down["rank"]) == (1, 2)
    assert up["provisional_factors"]["intraday_move"]["state"] == "used"
    assert up["provisional_factors"]["intraday_move"]["weight"] == "0.5"
    assert down["provisional_factors"]["intraday_move"]["state"] == "used"
    assert up["buy_strength"] > down["buy_strength"]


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


def test_missing_flow_reader_evidence_is_unavailable_and_never_zero():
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
    name = "intraday_investor_flow"
    assert validation[name]["validation_state"] == "provisional"
    assert validation[name]["source_state"] == "unavailable"
    assert validation[name]["first_stored_session"] is None
    assert validation[name]["source_reason"] == "evidence_missing"
    factor = row["factors"][name]
    assert factor["observation"] is None
    assert factor["percentile"] is None
    assert factor["reason"] == "missing"
    assert row["provisional_factors"][name]["state"] == "unused"
    assert row["provisional_factors"][name]["reason"] == "not_collected"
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


def test_factor_validation_carries_source_and_its_reason():
    sources = {
        "rsi_5m": {
            "source": provisional.RSI_5M_SOURCE,
            "source_state": "wired",
            "first_stored_session": date(2026, 11, 28),
            "first_stored_session_reason": None,
            "source_reason": None,
        },
        "sector_strength": {
            "source": provisional.SECTOR_SOURCE,
            "source_state": "unavailable",
            "first_stored_session": date(2026, 10, 1),
            "first_stored_session_reason": None,
            "source_reason": "not_enough_mapped_sectors",
        },
    }
    payload = build_payload(
        {"buy": [Candidate("000660", priced(2))]},
        CUTOFF,
        "kr",
        load_policy(),
        None,
        sources,
    )

    assert payload["factor_validation"]["rsi_5m"] == {
        "validation_state": "provisional",
        "source": "candidate_scoring.rsi_5m",
        "source_state": "wired",
        "first_stored_session": "2026-11-28",
        "first_stored_session_reason": None,
        "source_reason": None,
    }
    assert payload["factor_validation"]["sector_strength"] == {
        "validation_state": "provisional",
        "source": "invest_sector_strength",
        "source_state": "unavailable",
        "first_stored_session": "2026-10-01",
        "first_stored_session_reason": None,
        "source_reason": "not_enough_mapped_sectors",
    }
    assert payload["factor_validation"]["momentum"] == {
        "validation_state": "validated",
        "source": None,
        "source_state": "not_tracked",
        "first_stored_session": None,
        "first_stored_session_reason": "not_tracked",
        "source_reason": None,
    }


def test_validation_states_follow_the_declared_market():
    # A market where neither wired source applies: not_applicable, never
    # not_tracked, even though the reader returned nothing at all.
    upbit = build_payload(
        {"buy": [Candidate("KRW-BTC", {})]},
        CUTOFF,
        "upbit",
        load_policy(),
        None,
        {},
    )["factor_validation"]
    assert upbit["rsi_5m"]["source_state"] == "not_applicable"
    assert upbit["rsi_5m"]["source_reason"] is None
    assert upbit["sector_strength"]["source_state"] == "not_applicable"

    # A KR run whose caller supplied no evidence still asks about a tracked
    # source: unavailable with the reason, not "no source at all".
    kr = build_payload(
        {"buy": [Candidate("000660", priced(2))]},
        CUTOFF,
        "kr",
        load_policy(),
        None,
        {},
    )["factor_validation"]
    assert kr["rsi_5m"]["source_state"] == "unavailable"
    assert kr["rsi_5m"]["source_reason"] == "evidence_missing"
    assert kr["rsi_5m"]["first_stored_session_reason"] == "no_stored_session"
    assert kr["sector_strength"]["source_state"] == "unavailable"
    assert kr["sector_strength"]["source_reason"] == "evidence_missing"


def test_rsi_5m_is_not_applicable_outside_kr():
    assert "rsi_5m" in provisional.inapplicable_factors("us")
    assert "sector_strength" in provisional.inapplicable_factors("upbit")
    assert "event_direction" in provisional.inapplicable_factors("upbit")
    assert provisional.inapplicable_factors("kr") == set()
    assert provisional.inapplicable_factors("us") == {
        "rsi_5m",
        "intraday_investor_flow",
    }


# --- rsi_5m point in time: see test_rsi_5m_on_read.py (hk 8713) -------------


class _Rows:
    def __init__(self, rows):
        self.rows = rows

    def mappings(self):
        return SimpleNamespace(all=lambda: self.rows, one=lambda: self.rows[0])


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
        self.calls = []

    def begin_nested(self):
        return _RaisingNested(self.error) if self.error else _Nested()

    async def execute(self, statement, params=None):
        if "public.sector_strength_daily" in str(statement):
            return SimpleNamespace(scalar_one_or_none=lambda: None)
        if "sector_fingerprint" in str(statement):
            # The reuse probe (hk 8687) is not one of the queued reads.
            return _Rows(
                [{"max_ingested": None, "revision_id": 1, "mapping": "fixture"}]
            )
        self.calls.append((str(statement), params))
        return self.results.pop(0)


@pytest.fixture(autouse=True)
def _fresh_sector_strength_cache():
    clear_sector_strength_cache()
    yield
    clear_sector_strength_cache()


@pytest.mark.asyncio
async def test_empty_run_still_records_source_evidence():
    db = FakeDb(
        _Scalar(None),  # rsi_5m: no candidates, only the first stored session
        _Rows(sector_rows()),
        _Rows([]),  # no matching Toss rank rows
        _Scalar(None),
    )
    values: dict[str, dict[str, Observation]] = {}

    sources = await provisional.add_provisional_factors(db, "kr", CUTOFF, values)

    assert set(sources) == {
        "rsi_5m",
        "sector_strength",
        "event_direction",
        "intraday_move",
        "intraday_investor_flow",
    }
    assert sources["event_direction"]["source_state"] == "wired"
    assert sources["event_direction"]["covered_symbols"] == 0
    assert sources["rsi_5m"]["source_state"] == "wired"
    assert sources["rsi_5m"]["first_stored_session"] is None
    assert sources["rsi_5m"]["first_stored_session_reason"] == "no_stored_session"
    assert sources["sector_strength"]["source_state"] == "wired"
    assert sources["sector_strength"]["covered_symbols"] == 0
    assert sources["sector_strength"]["first_stored_session"] is not None
    # No candidate set means no settled bars and nothing to read.
    assert sources["intraday_move"]["source_state"] == "wired"
    assert sources["intraday_move"]["covered_symbols"] == 0
    assert sources["intraday_move"]["symbols"] == {}


@pytest.mark.asyncio
async def test_crypto_markets_read_only_the_intraday_move():
    # Upbit has no rsi_5m/sector/event reader; the move needs settled bars, so a
    # call without them reads nothing and reports the source as wired.
    db = FakeDb()

    sources = await provisional.add_provisional_factors(
        db, "upbit", CUTOFF, {"KRW-BTC": {}}
    )

    assert set(sources) == {"intraday_move"}
    assert sources["intraday_move"]["covered_symbols"] == 0
    assert sources["intraday_move"]["source_reason"] == "no_settled_bars"
    assert db.calls == []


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


def test_settled_through_walks_back_to_a_closed_session():
    # 14:00 KST: that day's 20:00 settlement is still ahead, so the last
    # settled day is the previous one.
    assert _settled_through("kr", CUTOFF) == DAY - timedelta(days=1)
    # After 20:00 KST the same day is settled.
    assert _settled_through("kr", kst(DAY, 20, 5)) == DAY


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
async def test_sector_strength_bounds_rows_by_settlement_in_sql():
    db = FakeDb(_Rows(sector_rows()))
    cutoff = settlement(kr_sessions()[-1]) + timedelta(minutes=10)

    await sector_strength_at(db, "kr", known_at=cutoff)

    statement, params = db.calls[0]
    assert "settled_through" in statement
    assert "(c.time AT TIME ZONE 'Asia/Seoul')::date <= :settled_through" in statement
    assert params == {
        "known_at": cutoff,
        "settled_through": kr_sessions()[-1],
    }


@pytest.mark.asyncio
async def test_sector_strength_bounds_us_rows_with_the_utc_session_date():
    db = FakeDb(_Rows([]))
    cutoff = datetime(2026, 12, 1, 10, tzinfo=UTC)

    await sector_strength_at(db, "us", known_at=cutoff)

    statement, _ = db.calls[0]
    assert "(c.time AT TIME ZONE 'UTC')::date <= :settled_through" in statement


@pytest.mark.asyncio
async def test_sector_strength_does_not_query_without_a_settled_day(monkeypatch):
    db = FakeDb()

    monkeypatch.setattr(
        "app.services.invest_sector_strength._settled_through",
        lambda market, known_at: None,
    )
    snapshot = await sector_strength_at(db, "kr", known_at=CUTOFF)

    assert db.calls == []
    assert snapshot.state == "no_data"
    assert snapshot.reason == "session_calendar_unavailable"
    assert snapshot.points == {}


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


def flow_rank(investor, side, symbol=None, amount=None, timing="usable"):
    return {
        "investor": investor,
        "side": side,
        "symbol": symbol,
        "amount_krw": Decimal(amount) if amount is not None else None,
        "timing": timing,
        "ranked_at": CUTOFF - timedelta(minutes=10),
        "first_received_at": CUTOFF - timedelta(minutes=9),
        "provisional": investor == "foreign",
    }


@pytest.mark.asyncio
async def test_flow_payload_counts_and_other_factors_golden():
    symbols = ("000660", "000270", "005930", "207940")
    values = {symbol: priced(i) for i, symbol in enumerate(symbols, 1)}
    cutoff = CUTOFF

    def build(sources=None):
        return build_payload(
            {"buy": [Candidate(symbol, factors) for symbol, factors in values.items()]},
            cutoff,
            "kr",
            load_policy(),
            factor_sources=sources,
        )

    baseline = {row["symbol"]: row for row in build()["buy"]}
    db = FakeDb(
        _Rows(
            [
                flow_rank("foreign", "buy", "000660", 1000),
                flow_rank("institution", "sell", "000660", 600),
                flow_rank("foreign", "sell", "000270", 1200),
                flow_rank("institution", "buy", "000270", 300),
                flow_rank("foreign", "buy", "005930", 500),
                flow_rank("institution", "buy", "207940", 2000, "unproven"),
            ]
        ),
        _Scalar(DAY),
    )
    flow = await provisional._add_investor_flow(db, cutoff, values)
    payload = build({"intraday_investor_flow": flow})
    by_symbol = {row["symbol"]: row for row in payload["buy"]}
    for symbol, expected in zip(symbols, ("400", "-900", None, None), strict=True):
        row = by_symbol[symbol]
        verdict = row["provisional_factors"]["intraday_investor_flow"]
        assert verdict["value"] == expected
        if expected is not None:
            assert verdict["state"] == "used"
            assert verdict["weight"] == "0.5"
            assert verdict["provisional"] is True
        for field in ("factors", "provisional_factors"):
            assert {
                k: v for k, v in row[field].items() if k != "intraday_investor_flow"
            } == {
                k: v
                for k, v in baseline[symbol][field].items()
                if k != "intraday_investor_flow"
            }
        assert row["data_readiness"] == baseline[symbol]["data_readiness"]
    assert (
        by_symbol["005930"]["provisional_factors"]["intraday_investor_flow"]["reason"]
        == "not_collected"
    )
    assert (
        by_symbol["207940"]["provisional_factors"]["intraday_investor_flow"]["reason"]
        == "time_unproven"
    )
    assert payload["factor_source_counts"]["intraday_investor_flow"] == {
        "loaded": 4,
        "usable_before_cutoff": 2,
        "used": 2,
    }
    assert payload["factor_validation"]["intraday_investor_flow"] == {
        "validation_state": "provisional",
        "source": "public.toss_investor_ranking_snapshots",
        "source_state": "wired",
        "first_stored_session": DAY.isoformat(),
        "first_stored_session_reason": None,
        "source_reason": None,
    }


@pytest.mark.asyncio
async def test_flow_is_stale_when_only_previous_session_has_data():
    values = {"000660": priced(1)}
    db = FakeDb(
        _Rows([flow_rank("foreign", "buy", "000660", 1000, "prior")]),
        _Scalar(DAY - timedelta(days=1)),
    )
    evidence = await provisional._add_investor_flow(db, CUTOFF, values)
    assert evidence["symbols"]["000660"]["reason"] == "stale"
    assert evidence["loaded"] == 1
    assert evidence["usable_before_cutoff"] == 0
    assert "intraday_investor_flow" not in values["000660"]


@pytest.mark.asyncio
@pytest.mark.parametrize("market", ["kr", "us", "upbit", "binance"])
async def test_chart_pattern_discovery_and_scoring(monkeypatch, market):
    known = CUTOFF - timedelta(hours=1)
    positions_board = "futures_close" if market == "binance" else "sell"
    boards = {
        "buy": {"UNPROVEN"},
        positions_board: {"HELD", "HELD_DOWN"},
        "cash_raising": set(),
        "futures_short": set(),
    }
    coverage = {
        "holdings": "snapshot_available",
        "holdings_oldest_observed_at": known.isoformat(),
        "positions": "snapshot_available",
        "positions_oldest_observed_at": known.isoformat(),
    }
    monkeypatch.setattr(
        inputs, "symbols_at", AsyncMock(return_value=(boards, coverage))
    )
    read = AsyncMock(
        return_value=(
            {
                symbol: Observation(
                    Decimal(value), known, known, "chart_pattern:rectangle"
                )
                for symbol, value in (
                    ("UP", "0.4"),
                    ("DOWN", "-0.9"),
                    ("HELD", "0.4"),
                    ("HELD_DOWN", "-0.9"),
                )
            },
            {"source_state": "wired", "first_stored_session": DAY},
        )
    )
    monkeypatch.setattr(inputs, "read_chart_patterns", read)
    monkeypatch.setattr(inputs, "daily_bars", AsyncMock(return_value={}))
    monkeypatch.setattr(inputs, "decision_closes", AsyncMock(return_value={}))
    monkeypatch.setattr(inputs, "price_factors", lambda *_: priced(1))
    for name in (
        "add_provisional_factors",
        "add_non_price",
        "_asset_exclusions",
        "_kr_inputs",
        "_upbit_exclusions",
    ):
        monkeypatch.setattr(inputs, name, AsyncMock(return_value={}))

    universe, coverage, sources = await inputs.load_candidates(None, market, CUTOFF)
    read.assert_awaited_once_with(None, market, CUTOFF)
    policy = load_policy()
    payload = build_payload(universe, CUTOFF, market, policy, coverage, sources)
    buy = {row["symbol"]: row for row in payload["buy"]}
    assert set(buy) == {"UP", "UNPROVEN"}
    assert {row["symbol"] for row in payload[positions_board]} == {"HELD", "HELD_DOWN"}
    assert "candidate_sources" not in payload[positions_board][0]
    assert buy["UP"]["candidate_sources"] == ["chart_pattern:rectangle"]
    used = buy["UP"]["provisional_factors"]["chart_pattern"]
    assert (used["state"], used["weight"], used["value"], used["source"]) == (
        "used",
        "0.5",
        "0.4",
        "chart_pattern:rectangle",
    )
    assert (
        buy["UNPROVEN"]["provisional_factors"]["chart_pattern"]["reason"]
        == "not_collected"
    )
    assert buy["UNPROVEN"]["data_readiness"] == buy["UP"]["data_readiness"]
    assert (
        payload["factor_validation"]["chart_pattern"]["first_stored_session"]
        == DAY.isoformat()
    )
    assert policy.factors["buy"]["chart_pattern"].direction == 1
    assert policy.factors["sell"]["chart_pattern"].direction == -1
    if market == "binance":
        (short,) = payload["futures_short"]
        assert short["symbol"] == "DOWN"
        assert short["candidate_sources"] == ["chart_pattern:rectangle"]
        assert short["provisional_factors"]["chart_pattern"]["value"] == "-0.9"
    else:
        assert payload["futures_short"] == []


def test_chart_pattern_age_uses_exchange_sessions_or_72_hours():
    cutoff = datetime(2026, 11, 30, 20, tzinfo=UTC)  # Monday after US Thanksgiving
    assert provisional._chart_pattern_floor("us", cutoff) == datetime(
        2026, 11, 24, 5, tzinfo=UTC
    )
    assert provisional._chart_pattern_floor("kr", cutoff) == kst(date(2026, 11, 26), 0)
    for market in ("upbit", "binance"):
        assert provisional._chart_pattern_floor(market, cutoff) == cutoff - timedelta(
            days=3
        )


@pytest.mark.asyncio
async def test_chart_pattern_rejects_neutral_squeeze_despite_positive_up_stats():
    known = CUTOFF - timedelta(hours=1)
    row = {
        "first_at": known,
        "kind": "rectangle",
        "direction": "up",
        "first_captured_at": known,
        "event_computed_at": known,
        "stats_computed_at": known,
        "expectancy_r_wide": Decimal("0.8"),
    }
    db = SimpleNamespace(
        begin_nested=lambda: AsyncMock(),
        execute=AsyncMock(
            return_value=SimpleNamespace(
                mappings=lambda: [
                    {
                        **row,
                        "symbol": "NEUTRAL",
                        "state": "squeeze",
                        "anchors": {"bias": None},
                    },
                    {
                        **row,
                        "symbol": "BIASED",
                        "state": "forming",
                        "anchors": {"bias": "bullish"},
                    },
                    {**row, "symbol": "BREAKOUT", "state": "broke_up", "anchors": {}},
                ]
            )
        ),
    )
    observations, evidence = await provisional.read_chart_patterns(db, "upbit", CUTOFF)
    values = {"NEUTRAL": {}, "BIASED": {}, "BREAKOUT": {}}
    provisional.attach_chart_patterns(values, observations, evidence)
    assert observations.keys() == {"BIASED", "BREAKOUT"}
    assert values["NEUTRAL"] == {}
    assert evidence["symbols"]["NEUTRAL"]["reason"] == "not_collected"
