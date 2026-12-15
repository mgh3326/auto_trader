"""hk 7900: every provisional factor on every row is used or has one reason.

The closed set of unused reasons is ``not_collected``, ``time_unproven``,
``stale`` and ``not_applicable``. Each test builds a run from the readers'
evidence (fake database rows), so the reason comes from the read, not from a
hand-written verdict.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest

from app.services.candidate_scoring import event_direction as ed
from app.services.candidate_scoring import provisional
from app.services.candidate_scoring.policy import load_policy
from app.services.candidate_scoring.ranking import Candidate, Observation
from app.services.candidate_scoring.runs import build_payload
from app.services.invest_sector_strength import (
    SectorStrengthPoint,
    SectorStrengthSnapshot,
)
from app.services.research_candles.rsi_5m import observe_day
from tests.services.candidate_scoring.rsi_5m_fixture import (
    WAVE,
    bucket_minutes,
    session_minutes,
)

pytestmark = pytest.mark.unit

KST = ZoneInfo("Asia/Seoul")
ET = ZoneInfo("America/New_York")
CUTOFF = datetime(2026, 11, 30, 5, 2, tzinfo=UTC)  # 14:02 KST
DAY = CUTOFF.astimezone(KST).date()
CUTOFF_US = datetime(2026, 11, 30, 10, 0, tzinfo=ET)
PRICE_FACTORS = ("momentum", "distance_to_support", "rsi", "volatility", "turnover")
PROVISIONAL = (
    "rsi_5m",
    "sector_strength",
    "event_direction",
    "intraday_move",
    "intraday_investor_flow",
    "chart_pattern",
)
UNUSED_KEYS = {"value": None, "weight": None, "source": None, "label": None}


def kst(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=KST)


def priced(value: int, cutoff: datetime = CUTOFF) -> dict[str, Observation]:
    known = cutoff - timedelta(hours=1)
    return {
        name: Observation(Decimal(value), known, known, "fixture")
        for name in PRICE_FACTORS
    }


def unused(reason: str) -> dict:
    return {"state": "unused", "reason": reason, **UNUSED_KEYS}


def rsi_minutes(symbol="000660", **kwargs):
    """Seventeen complete buckets whose last one starts 13:55 KST (closes 14:00)."""
    return session_minutes(symbol, DAY, WAVE, open_at=(12, 35), **kwargs)


class _Tuples(list):
    """Rows of an executed minute query, iterated as plain tuples."""


def minute_rows(minutes):
    return _Tuples(
        (row.symbol, row.venue, row.time_utc, row.close, row.retrieved_at)
        for row in minutes
    )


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
    def __init__(self, error=None):
        self.error = error

    async def __aenter__(self):
        if self.error is not None:
            raise self.error

    async def __aexit__(self, *exception):
        return False


class _AbsentTable(Exception):
    sqlstate = "42P01"


class FakeDb:
    def __init__(self, *results, error=None):
        self.results = list(results)
        self.error = error

    def begin_nested(self):
        return _Nested(self.error)

    async def execute(self, statement, params=None):
        return self.results.pop(0)


def kr_payload(values, sources, cutoff=CUTOFF, board="buy"):
    return build_payload(
        {board: [Candidate(symbol, factors) for symbol, factors in values.items()]},
        cutoff,
        "kr",
        load_policy(),
        None,
        sources,
    )


def by_symbol(rows):
    return {row["symbol"]: row for row in rows}


# --- every row carries every provisional factor ----------------------------


def test_every_provisional_factor_is_on_every_row_with_one_verdict():
    payload = kr_payload({"000660": priced(2), "000270": priced(1)}, {})
    for row in payload["buy"]:
        assert set(row["provisional_factors"]) == set(PROVISIONAL)
        for entry in row["provisional_factors"].values():
            if entry["state"] == "used":
                assert entry["reason"] is None
            else:
                assert entry["reason"] in provisional.UNUSED_REASONS
                assert entry["value"] is None


# --- not_collected ---------------------------------------------------------


@pytest.mark.asyncio
async def test_no_stored_minutes_is_not_collected_on_every_kr_row():
    db = FakeDb(minute_rows([]), _Tuples(), _Scalar(None))
    values = {"000660": priced(2), "000270": priced(1), "005930": priced(3)}

    evidence = await provisional._add_rsi_5m(db, CUTOFF, values)
    payload = kr_payload(values, {"rsi_5m": evidence})

    rows = payload["buy"]
    assert len(rows) == 3
    for row in rows:
        assert row["provisional_factors"]["rsi_5m"] == unused("not_collected")
        assert row["factors"]["rsi_5m"]["observation"] is None
    assert payload["factor_validation"]["rsi_5m"]["source_state"] == "wired"


@pytest.mark.asyncio
async def test_symbol_without_minutes_is_not_collected():
    db = FakeDb(
        minute_rows(rsi_minutes("000660")), _Tuples(), _Scalar(date(2026, 11, 27))
    )
    values = {"000660": priced(2), "000270": priced(1)}

    evidence = await provisional._add_rsi_5m(db, CUTOFF, values)
    rows = by_symbol(kr_payload(values, {"rsi_5m": evidence})["buy"])

    assert rows["000270"]["provisional_factors"]["rsi_5m"] == unused("not_collected")
    assert rows["000660"]["provisional_factors"]["rsi_5m"]["state"] == "used"


def test_declared_slot_without_reader_is_not_collected():
    row = kr_payload({"000660": priced(2)}, {})["buy"][0]
    assert row["provisional_factors"]["intraday_investor_flow"] == unused(
        "not_collected"
    )


# --- time_unproven ---------------------------------------------------------


@pytest.mark.asyncio
async def test_late_received_latest_bucket_is_time_unproven_not_an_earlier_value():
    # At 14:02 the latest closed bucket is 13:55 (closes 14:00). Its last
    # minute is received at 14:09, after the cutoff. The 13:50 bucket was
    # complete in time, but it is not the deciding bucket: the factor is
    # unused, not filled from the earlier value.
    minutes = session_minutes("000660", DAY, WAVE[:16], open_at=(12, 35))
    minutes += bucket_minutes(
        "000660",
        kst(DAY, 13, 55),
        WAVE[16],
        late={4: timedelta(minutes=9)},
    )
    db = FakeDb(minute_rows(minutes), _Tuples(), _Scalar(date(2026, 11, 27)))
    values = {"000660": priced(2), "000270": priced(1)}

    evidence = await provisional._add_rsi_5m(db, CUTOFF, values)
    payload = kr_payload(values, {"rsi_5m": evidence})
    row = by_symbol(payload["buy"])["000660"]

    assert row["provisional_factors"]["rsi_5m"] == unused("time_unproven")
    assert row["factors"]["rsi_5m"]["observation"] is None
    assert "rsi_5m" not in values["000660"]


@pytest.mark.asyncio
async def test_latest_bucket_received_after_cutoff_is_time_unproven():
    late = bucket_minutes("000660", kst(DAY, 13, 55), 100, delay=timedelta(minutes=10))
    db = FakeDb(minute_rows(late), _Scalar(None))
    values = {"000660": priced(2)}

    evidence = await provisional._add_rsi_5m(db, CUTOFF, values)
    row = kr_payload(values, {"rsi_5m": evidence})["buy"][0]

    assert row["provisional_factors"]["rsi_5m"] == unused("time_unproven")


def test_ranking_rejects_a_value_observed_after_the_cutoff_as_time_unproven():
    # Without a reader verdict, the ranking's own time check decides.
    late = Observation(Decimal("1"), CUTOFF - timedelta(hours=1), CUTOFF, "x")
    values = {"000660": {**priced(2), "event_direction": late}}
    row = kr_payload(values, {})["buy"][0]

    assert row["provisional_factors"]["event_direction"] == unused("time_unproven")


# --- stale -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_symbol_whose_latest_minutes_are_from_a_previous_session_day_is_stale():
    previous = DAY - timedelta(days=3)
    db = FakeDb(minute_rows([]), _Tuples([("000660",)]), _Scalar(previous))
    values = {"000660": priced(2)}

    evidence = await provisional._add_rsi_5m(db, CUTOFF, values)
    row = kr_payload(values, {"rsi_5m": evidence})["buy"][0]

    assert row["provisional_factors"]["rsi_5m"] == unused("stale")


@pytest.mark.asyncio
async def test_old_sector_view_is_stale(monkeypatch):
    settled = kst(DAY - timedelta(days=10), 20)
    snapshot = SectorStrengthSnapshot(
        "kr",
        "ready",
        None,
        settled.date(),
        settled,
        {"000660": SectorStrengthPoint("tech", Decimal("0.7"), settled)},
        date(2025, 1, 2),
    )

    async def fake(db, market, *, known_at):
        return snapshot

    monkeypatch.setattr("app.services.invest_sector_strength.sector_strength_at", fake)
    values = {"000660": priced(2)}

    evidence = await provisional._add_sector_strength(None, "kr", CUTOFF, values)
    row = kr_payload(values, {"sector_strength": evidence})["buy"][0]

    assert "sector_strength" not in values["000660"]
    assert row["provisional_factors"]["sector_strength"] == unused("stale")


def test_ranking_stale_observation_maps_to_stale():
    known = CUTOFF - timedelta(hours=1)
    old = Observation(Decimal("1"), known, known, "x", stale=True)
    row = kr_payload({"000660": {**priced(2), "event_direction": old}}, {})["buy"][0]

    assert row["provisional_factors"]["event_direction"] == unused("stale")


# --- not_applicable --------------------------------------------------------


def test_market_without_the_factor_is_not_applicable():
    us = build_payload(
        {"buy": [Candidate("AAPL", priced(2, CUTOFF_US))]},
        CUTOFF_US,
        "us",
        load_policy(),
        None,
        {},
    )["buy"][0]["provisional_factors"]
    assert us["rsi_5m"] == unused("not_applicable")
    assert us["intraday_investor_flow"] == unused("not_applicable")
    assert us["event_direction"]["reason"] != "not_applicable"

    upbit = build_payload(
        {"buy": [Candidate("KRW-BTC", priced(2))]},
        CUTOFF,
        "upbit",
        load_policy(),
        None,
        {},
    )["buy"][0]["provisional_factors"]
    assert upbit["rsi_5m"] == unused("not_applicable")
    assert upbit["sector_strength"] == unused("not_applicable")
    assert upbit["event_direction"] == unused("not_applicable")
    # The move applies to Upbit; no evidence was supplied for it here.
    assert upbit["intraday_move"] == unused("not_collected")
    assert upbit["intraday_investor_flow"] == unused("not_applicable")


def test_board_that_does_not_score_the_factor_is_not_applicable():
    known = CUTOFF - timedelta(hours=1)
    payload = build_payload(
        {
            "buy": [Candidate("000660", priced(2))],
            "cash_raising": [
                Candidate(
                    "459580",
                    {"turnover": Observation(Decimal(5), known, known, "fixture")},
                )
            ],
        },
        CUTOFF,
        "kr",
        load_policy(),
        None,
        {},
    )
    row = payload["cash_raising"][0]
    assert row["provisional_factors"] == dict.fromkeys(
        PROVISIONAL, unused("not_applicable")
    )


# --- used ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_admissible_latest_bucket_is_used_at_half_weight():
    minutes = rsi_minutes("000660") + rsi_minutes("000270")
    expected = next(
        row
        for row in observe_day(minutes, as_of=CUTOFF - timedelta(seconds=1))
        if (row.symbol, row.bucket_start) == ("000660", kst(DAY, 13, 55))
    )
    db = FakeDb(minute_rows(minutes), _Scalar(date(2026, 11, 27)))
    values = {"000660": priced(2), "000270": priced(1)}

    evidence = await provisional._add_rsi_5m(db, CUTOFF, values)
    row = by_symbol(kr_payload(values, {"rsi_5m": evidence})["buy"])["000660"]

    assert row["provisional_factors"]["rsi_5m"] == {
        "state": "used",
        "reason": None,
        "value": str(Decimal(str(expected.rsi))),
        "weight": "0.5",
        "source": "rsi_5m:KRX",
        "label": "점수 반영 · 미검증",
    }
    assert row["factors"]["rsi_5m"]["percentile"] is not None


# --- event_direction -------------------------------------------------------


def _us_analyst_row(symbol, *, action, prior, current, uuid):
    received = datetime(2026, 11, 27, 20, 0, tzinfo=KST)
    return {
        "id": 1,
        "event_uuid": uuid,
        "symbol": symbol,
        "event_date": date(2026, 11, 27),
        "published_at": None,
        "provider_created_at": None,
        "first_received_at": received,
        "created_at": received,
        "updated_at": received,
        "revised_at": None,
        "raw_payload_json": {
            "action_company": action,
            "action_pt": None,
            "rating_prior": prior,
            "rating_current": current,
            "time": "14:52:07",
        },
        "pt_actual": None,
        "pt_previous": None,
        "value_created_at": received,
        "value_updated_at": received,
    }


def _patch_event_sources(monkeypatch, *, us_analyst=(), earnings=()):
    async def fetch(db, query, params, *, expanding=True):
        if "analyst_rating" in query:
            return [row for row in us_analyst if row["symbol"] in params["symbols"]]
        if "earnings" in query:
            return [row for row in earnings if row["symbol"] in params["symbols"]]
        return []

    monkeypatch.setattr(ed, "_fetch", fetch)


@pytest.mark.asyncio
async def test_analyst_upgrade_is_used_with_its_source_and_missing_is_not_collected(
    monkeypatch,
):
    _patch_event_sources(
        monkeypatch,
        us_analyst=[
            _us_analyst_row(
                "AAPL",
                action="Upgrades",
                prior="Hold",
                current="Buy",
                uuid=UUID("11111111-2222-3333-4444-555555555555"),
            ),
            _us_analyst_row(
                "NVDA",
                action="Downgrades",
                prior="Buy",
                current="Hold",
                uuid=UUID("66666666-2222-3333-4444-555555555555"),
            ),
        ],
    )
    values = {symbol: priced(2, CUTOFF_US) for symbol in ("AAPL", "MSFT", "NVDA")}

    evidence = await provisional._add_event_direction(None, "us", CUTOFF_US, values)
    payload = build_payload(
        {"buy": [Candidate(symbol, factors) for symbol, factors in values.items()]},
        CUTOFF_US,
        "us",
        load_policy(),
        None,
        {"event_direction": evidence},
    )
    rows = by_symbol(payload["buy"])

    assert rows["AAPL"]["provisional_factors"]["event_direction"] == {
        "state": "used",
        "reason": None,
        "value": "1",
        "weight": "0.5",
        "source": "analyst_action",
        "label": "점수 반영 · 미검증",
    }
    assert rows["AAPL"]["factors"]["event_direction"]["observation"]["source"] == (
        f"{ed.SOURCE_BENZINGA_ANALYST}:{ed._event_ref(UUID('11111111-2222-3333-4444-555555555555'))}"
    )
    assert rows["NVDA"]["provisional_factors"]["event_direction"]["value"] == "-1"
    assert rows["MSFT"]["provisional_factors"]["event_direction"] == unused(
        "not_collected"
    )
    assert payload["rules"]["buy"]["event_direction"]["weight"] == "0.5"
    assert payload["factor_validation"]["event_direction"]["source_state"] == "wired"
    assert evidence["covered_symbols"] == 2


@pytest.mark.asyncio
async def test_explicit_neutral_is_a_used_zero(monkeypatch):
    _patch_event_sources(
        monkeypatch,
        us_analyst=[
            _us_analyst_row(
                "AAPL",
                action="Maintains",
                prior="Buy",
                current="Buy",
                uuid=UUID("11111111-2222-3333-4444-555555555555"),
            )
        ],
    )
    values = {"AAPL": priced(2, CUTOFF_US)}

    evidence = await provisional._add_event_direction(None, "us", CUTOFF_US, values)

    assert values["AAPL"]["event_direction"].value == Decimal(0)
    assert evidence["symbols"]["AAPL"] == {"reason": None, "source": "analyst_action"}


def test_event_direction_labels_are_closed():
    assert provisional.event_direction_label(ed.SOURCE_TOSS_AI) == "toss_ai"
    assert provisional.event_direction_label(ed.SOURCE_NAVER_ANALYST) == (
        "analyst_action"
    )
    assert provisional.event_direction_label("benzinga:earnings") == ("earnings_result")
    assert provisional.event_direction_label("finnhub:earnings") == ("earnings_result")
    assert provisional.event_direction_label("unknown") is None
