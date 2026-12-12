"""hk 8713: the 5-minute RSI factor is computed from stored minutes at read time.

The golden tests pin the on-read value to what the retired recorder
(``observe_day`` of ``research_candles.rsi_5m``) would have stored for the same
minutes; the point-in-time tests pin the decision-bucket rule.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from app.services.candidate_scoring import changes, provisional
from app.services.research_candles.rsi_5m import GRACE, observe_day
from tests.services.candidate_scoring.rsi_5m_fixture import (
    BUCKET,
    MINUTE,
    WAVE,
    bucket_minutes,
    bucket_start,
    kst,
    session_minutes,
)

pytestmark = pytest.mark.unit

DAY = date(2026, 11, 30)
SYMBOL = "000660"
OTHER = "000270"


def end_of(index: int) -> datetime:
    return bucket_start(DAY, index) + BUCKET


def stored_row(minutes, cutoff, symbol=SYMBOL, venue="KRX", index=16):
    """What a recorder one second before the cutoff stored for the bucket."""
    start = bucket_start(DAY, index)
    rows = observe_day(minutes, as_of=cutoff - timedelta(seconds=1))
    return next(
        (
            row
            for row in rows
            if (row.symbol, row.venue, row.bucket_start) == (symbol, venue, start)
        ),
        None,
    )


# --- golden: on-read equals what the recorder would have stored -------------


@pytest.mark.parametrize("index", range(17))
def test_on_read_value_equals_the_stored_value_for_every_bucket(index):
    minutes = session_minutes(SYMBOL, DAY, WAVE) + session_minutes(
        SYMBOL, DAY, [500 - close for close in WAVE], venue="NTX"
    )
    cutoff = end_of(index) + timedelta(seconds=30)
    stored = stored_row(minutes, cutoff, index=index)
    assert stored is not None

    observations, reasons = provisional.rsi_5m_decisions(minutes, cutoff)

    if stored.rsi is None:
        assert observations == {}
        assert reasons == {SYMBOL: "not_collected"}
        return
    assert reasons == {}
    observation = observations[SYMBOL]
    assert observation.value == Decimal(str(stored.rsi))
    assert observation.event_at == stored.bucket_start
    assert observation.first_observed_at == stored.first_received_at
    assert observation.source == "rsi_5m:KRX"
    assert observation.unavailable_reason(cutoff) is None


def test_short_bucket_confirmed_by_grace_equals_the_stored_value():
    minutes = session_minutes(SYMBOL, DAY, WAVE[:16])
    # The 17th bucket never gets its third minute.
    minutes += bucket_minutes(
        SYMBOL, bucket_start(DAY, 16), WAVE[16], offsets=(0, 1, 3, 4)
    )
    cutoff = end_of(16) + GRACE + timedelta(seconds=1)
    stored = stored_row(minutes, cutoff)
    assert stored is not None and stored.rsi is not None

    observations, reasons = provisional.rsi_5m_decisions(minutes, cutoff)

    assert reasons == {}
    assert observations[SYMBOL].value == Decimal(str(stored.rsi))
    # Known only once the grace period ended.
    assert observations[SYMBOL].first_observed_at == end_of(16) + GRACE


def test_krx_answers_before_ntx_and_each_venue_has_its_own_history():
    minutes = session_minutes(SYMBOL, DAY, WAVE) + session_minutes(
        SYMBOL, DAY, [500 - close for close in WAVE], venue="NTX"
    )
    cutoff = end_of(16) + timedelta(seconds=30)

    observation = provisional.rsi_5m_decisions(minutes, cutoff)[0][SYMBOL]

    assert observation.source == "rsi_5m:KRX"
    assert observation.value == Decimal(str(stored_row(minutes, cutoff).rsi))
    ntx = provisional.rsi_5m_decisions(
        [row for row in minutes if row.venue == "NTX"], cutoff
    )[0][SYMBOL]
    assert ntx.source == "rsi_5m:NTX"
    assert ntx.value != observation.value


# --- point in time ----------------------------------------------------------


def test_decision_bucket_must_have_closed_strictly_before_the_cutoff():
    minutes = session_minutes(SYMBOL, DAY, WAVE)
    # Exactly at the end of the 17th bucket it is not closed yet: the 16th
    # decides, its own value (not an older one) is reported.
    cutoff = end_of(16)

    observation = provisional.rsi_5m_decisions(minutes, cutoff)[0][SYMBOL]

    assert observation.event_at == bucket_start(DAY, 15)
    assert observation.first_observed_at < cutoff


def test_a_minute_received_after_the_cutoff_makes_the_bucket_time_unproven():
    cutoff = end_of(16) + timedelta(seconds=30)
    minutes = session_minutes(SYMBOL, DAY, WAVE[:16])
    minutes += bucket_minutes(
        SYMBOL,
        bucket_start(DAY, 16),
        WAVE[16],
        late={4: timedelta(seconds=90)},  # the last minute arrives after cutoff
    )
    # The 16th bucket alone would answer; the late 17th must not fall back to it.
    assert provisional.rsi_5m_decisions(minutes[:-5], cutoff)[0][SYMBOL].event_at == (
        bucket_start(DAY, 15)
    )

    observations, reasons = provisional.rsi_5m_decisions(minutes, cutoff)

    assert observations == {}
    assert reasons == {SYMBOL: "time_unproven"}


def test_a_bucket_received_entirely_after_the_cutoff_never_falls_back():
    cutoff = end_of(15) + timedelta(seconds=30)
    minutes = session_minutes(SYMBOL, DAY, WAVE[:15])
    minutes += bucket_minutes(
        SYMBOL, bucket_start(DAY, 15), WAVE[15], delay=timedelta(minutes=10)
    )

    observations, reasons = provisional.rsi_5m_decisions(minutes, cutoff)

    assert observations == {}
    assert reasons == {SYMBOL: "time_unproven"}


def test_an_incomplete_bucket_within_the_grace_period_never_falls_back():
    minutes = session_minutes(SYMBOL, DAY, WAVE[:16])
    minutes += bucket_minutes(
        SYMBOL, bucket_start(DAY, 16), WAVE[16], offsets=(0, 1, 3, 4)
    )
    cutoff = end_of(16) + GRACE - timedelta(seconds=1)

    observations, reasons = provisional.rsi_5m_decisions(minutes, cutoff)

    assert observations == {}
    assert reasons == {SYMBOL: "time_unproven"}


def test_the_grace_confirmation_instant_must_precede_the_cutoff():
    minutes = session_minutes(SYMBOL, DAY, WAVE[:16])
    minutes += bucket_minutes(
        SYMBOL, bucket_start(DAY, 16), WAVE[16], offsets=(0, 1, 3, 4)
    )

    exactly = provisional.rsi_5m_decisions(minutes, end_of(16) + GRACE)
    after = provisional.rsi_5m_decisions(
        minutes, end_of(16) + GRACE + timedelta(seconds=1)
    )

    assert exactly[1] == {SYMBOL: "time_unproven"}
    assert SYMBOL in after[0]


def test_a_minute_received_after_the_cutoff_in_the_history_changes_nothing():
    cutoff = end_of(16) + timedelta(seconds=30)
    clean = session_minutes(SYMBOL, DAY, WAVE)
    skipped = bucket_start(DAY, 6) + 4 * MINUTE  # carries the bucket close
    late = [
        replace(row, retrieved_at=row.retrieved_at + timedelta(hours=2))
        if row.time_utc == skipped
        else row
        for row in clean
    ]
    without = [row for row in clean if row.time_utc != skipped]

    assert (
        provisional.rsi_5m_decisions(late, cutoff)[0][SYMBOL].value
        == provisional.rsi_5m_decisions(without, cutoff)[0][SYMBOL].value
    )
    # The late minute is not part of the value: it differs from the full one.
    assert (
        provisional.rsi_5m_decisions(late, cutoff)[0][SYMBOL].value
        != provisional.rsi_5m_decisions(clean, cutoff)[0][SYMBOL].value
    )


def test_fewer_buckets_than_the_wilder_warm_up_are_not_collected():
    cutoff = end_of(13) + timedelta(seconds=30)
    minutes = session_minutes(SYMBOL, DAY, WAVE[:14])

    observations, reasons = provisional.rsi_5m_decisions(minutes, cutoff)

    assert observations == {}
    assert reasons == {SYMBOL: "not_collected"}


def test_an_undefined_rsi_is_not_collected_and_does_not_fall_through_to_ntx():
    flat = session_minutes(SYMBOL, DAY, [100] * 17)
    ntx = session_minutes(SYMBOL, DAY, WAVE, venue="NTX")
    cutoff = end_of(16) + timedelta(seconds=30)

    observations, reasons = provisional.rsi_5m_decisions(flat + ntx, cutoff)

    assert observations == {}
    assert reasons == {SYMBOL: "not_collected"}


def test_symbols_with_only_earlier_days_are_stale():
    cutoff = end_of(16) + timedelta(seconds=30)
    minutes = session_minutes(SYMBOL, DAY, WAVE)

    observations, reasons = provisional.rsi_5m_decisions(
        minutes, cutoff, earlier={OTHER, SYMBOL}
    )

    assert set(observations) == {SYMBOL}
    assert reasons == {OTHER: "stale"}


def test_a_closed_bucket_on_an_earlier_day_is_stale_not_a_value():
    previous = DAY - timedelta(days=1)
    minutes = session_minutes(SYMBOL, previous, WAVE)
    cutoff = end_of(0) + timedelta(seconds=30)

    observations, reasons = provisional.rsi_5m_decisions(minutes, cutoff)

    assert observations == {}
    assert reasons == {SYMBOL: "stale"}


# --- reader ------------------------------------------------------------------


class _Rows(list):
    """An executed statement's rows, iterated as tuples."""


class _Scalar:
    def __init__(self, value):
        self.value = value

    def scalar(self):
        return self.value


class FakeDb:
    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    async def execute(self, statement, params=None):
        self.calls.append((str(statement), params))
        return self.results.pop(0)


def _tuples(minutes):
    return _Rows(
        (row.symbol, row.venue, row.time_utc, row.close, row.retrieved_at)
        for row in minutes
    )


@pytest.mark.asyncio
async def test_reader_attaches_the_computed_value_and_the_first_stored_session():
    cutoff = end_of(16) + timedelta(seconds=30)
    minutes = session_minutes(SYMBOL, DAY, WAVE)
    db = FakeDb(_tuples(minutes), _Rows([(OTHER,)]), _Scalar(date(2026, 11, 27)))
    values = {SYMBOL: {}, OTHER: {}, "005930": {}}

    evidence = await provisional._add_rsi_5m(db, cutoff, values)

    assert values[SYMBOL]["rsi_5m"].value == Decimal(
        str(stored_row(minutes, cutoff).rsi)
    )
    assert evidence["source"] == provisional.RSI_5M_SOURCE
    assert evidence["source_state"] == "wired"
    assert evidence["first_stored_session"] == date(2026, 11, 27)
    assert evidence["covered_symbols"] == evidence["usable_before_cutoff"] == 1
    assert evidence["loaded"] == 2
    assert evidence["symbols"] == {
        SYMBOL: {"reason": None, "source": "rsi_5m:KRX"},
        OTHER: {"reason": "stale", "source": None},
        "005930": {"reason": "not_collected", "source": None},
    }
    statement, params = db.calls[0]
    assert "public.kr_candles_1m_evidence" in statement
    assert params == {"day": DAY, "symbols": sorted(values), "cutoff": cutoff}
    # Only the symbols without a closed bucket today are probed for earlier days.
    earlier_params = db.calls[1][1]
    assert earlier_params["symbols"] == [OTHER, "005930"]
    assert earlier_params["before"] == kst(DAY, 0)
    assert earlier_params["cutoff"] == cutoff
    assert all("kr_rsi_5m" not in call[0] for call in db.calls)


@pytest.mark.asyncio
async def test_reader_without_candidates_reads_only_the_first_session():
    db = FakeDb(_Scalar(None))

    evidence = await provisional._add_rsi_5m(db, end_of(16), {})

    assert len(db.calls) == 1
    assert evidence["source_state"] == "wired"
    assert evidence["first_stored_session_reason"] == "no_stored_session"
    assert evidence["symbols"] == {}


# --- retired store -----------------------------------------------------------


def test_change_detection_watches_minute_receipts_not_the_rsi_store():
    names = [source.name for source in changes._MARKET_SOURCES["kr"]]

    assert "public.kr_candles_1m" in names
    assert all("rsi" not in name for name in names)
    assert all(
        "kr_rsi_5m" not in source.query for source in changes._MARKET_SOURCES["kr"]
    )
    assert all(
        "kr_rsi_5m" not in table
        for source in changes._MARKET_SOURCES["kr"]
        for table in source.optional_tables
    )


def test_only_a_note_still_names_the_retired_table_in_app_and_scripts():
    root = Path(__file__).resolve().parents[3]
    hits = {
        str(path.relative_to(root))
        for folder in ("app", "scripts")
        for path in (root / folder).rglob("*.py")
        if "research.kr_rsi_5m" in path.read_text(encoding="utf-8")
    }

    assert hits == {"app/services/research_candles/rsi_5m.py"}
    note = (root / "app/services/research_candles/rsi_5m.py").read_text("utf-8")
    assert note.count("research.kr_rsi_5m") == 1
    assert note.index("research.kr_rsi_5m") < note.index("from collections")
    assert not (root / "scripts/record_rsi_5m.py").exists()
    assert not (root / "deploy/dagu/at-rsi-5m").exists()
