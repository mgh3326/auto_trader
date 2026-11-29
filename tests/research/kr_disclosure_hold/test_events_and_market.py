"""Synthetic-fixture tests for the disclosure hold state and the candidate fills.

No database, no network: every row is built in the test.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from research.kr_disclosure_hold import spec
from research.kr_disclosure_hold.events import (
    Receipt,
    dilution_kind,
    hold_state,
    receipt_from_row,
)
from research.kr_disclosure_hold.market import (
    MinuteBar,
    compute_day_features,
    fill_candidate,
    select_candidates,
)
from research.kr_disclosure_hold.spec import KST

DAY = date(2026, 10, 12)  # a Monday
DECISION_AT = datetime(2026, 10, 12, 9, 15, tzinfo=KST)


def kst(day: date, hh: int, mm: int) -> datetime:
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=KST).astimezone(UTC)


# ---- dilution classification -------------------------------------------------


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("유상증자결정", "rights_issue"),
        ("[기재정정]유상증자결정", "rights_issue"),
        ("주요사항보고서(유상증자결정)", "rights_issue"),
        ("전환사채권발행결정", "convertible_bond"),
        ("주요사항보고서(신주인수권부사채권발행결정)", "bond_with_warrant"),
        ("자기주식취득결정", None),
        ("무상증자결정", None),
        ("자회사의 주요경영사항", None),
        ("", None),
        (None, None),
    ],
)
def test_dilution_kind_is_the_closed_prefix_set(name, kind):
    assert dilution_kind(name) == kind


# ---- receipt time -------------------------------------------------------------


def test_receipt_prefers_published_minute_then_rcept_time_then_date():
    published = receipt_from_row(
        {
            "report_nm": "유상증자결정",
            "event_date": DAY,
            "published_at": kst(DAY, 8, 42),
            "published_precision": "minute",
            "first_received_at": kst(DAY, 9, 0),
            "rcept_dt_text": "20261012 07:00",
        }
    )
    assert published.source == "published_at"
    assert published.receipt_at == kst(DAY, 8, 42)

    timed = receipt_from_row(
        {
            "report_nm": "전환사채권발행결정",
            "event_date": DAY,
            "published_at": None,
            "published_precision": "date",
            "first_received_at": None,
            "rcept_dt_text": "20261012 08:05",
        }
    )
    assert timed.source == "dart_receipt_time"
    assert timed.receipt_at == kst(DAY, 8, 5)
    assert timed.precision == "minute"

    dated = receipt_from_row(
        {
            "report_nm": "유상증자결정",
            "event_date": DAY,
            "published_at": None,
            "published_precision": "date",
            "first_received_at": None,
            "rcept_dt_text": "20261012",
        }
    )
    assert dated.receipt_at is None and dated.precision == "date"


def test_receipt_rejects_naive_timestamps():
    with pytest.raises(ValueError):
        receipt_from_row(
            {
                "report_nm": "유상증자결정",
                "event_date": DAY,
                "published_at": datetime(2026, 10, 12, 8, 0),
                "published_precision": "minute",
                "first_received_at": None,
                "rcept_dt_text": None,
            }
        )


# ---- hold states --------------------------------------------------------------


def _rec(**kw) -> Receipt:
    base = {
        "kind": "rights_issue",
        "event_date": DAY,
        "receipt_at": None,
        "precision": "date",
        "first_received_at": None,
        "source": "date_only",
    }
    base.update(kw)
    return Receipt(**base)


def test_timed_receipt_before_decision_is_held():
    state, kinds = hold_state(
        [_rec(receipt_at=kst(DAY, 8, 0), precision="minute", source="published_at")],
        DECISION_AT,
        DAY,
        True,
    )
    assert state == spec.STATE_HELD
    assert kinds == ("rights_issue",)


def test_receipt_after_decision_is_ignored():
    state, _ = hold_state(
        [_rec(receipt_at=kst(DAY, 10, 0), precision="minute")], DECISION_AT, DAY, True
    )
    assert state == spec.STATE_NONE


def test_received_before_but_ingested_after_decision_is_late_not_held():
    rec = _rec(
        receipt_at=kst(DAY, 8, 0),
        precision="minute",
        first_received_at=kst(DAY, 10, 30),
    )
    state, kinds = hold_state([rec], DECISION_AT, DAY, True)
    assert state == spec.STATE_LATE_INGEST
    assert kinds == ()


def test_date_only_on_prior_session_is_held_when_ingested_before_decision():
    rec = _rec(
        event_date=DAY - timedelta(days=1),
        first_received_at=kst(DAY - timedelta(days=1), 19, 0),
    )
    assert hold_state([rec], DECISION_AT, DAY, True)[0] == spec.STATE_HELD


def test_date_only_on_decision_day_without_time_is_unknown():
    assert hold_state([_rec()], DECISION_AT, DAY, True)[0] == spec.STATE_UNKNOWN_TIME


def test_collection_gap_is_reported_only_when_nothing_is_proven():
    assert hold_state([], DECISION_AT, DAY, False)[0] == spec.STATE_NOT_COLLECTED
    held = _rec(
        event_date=DAY - timedelta(days=2),
        first_received_at=kst(DAY - timedelta(days=2), 18, 0),
    )
    assert hold_state([held], DECISION_AT, DAY, False)[0] == spec.STATE_HELD


def test_no_disclosure_with_complete_collection():
    assert hold_state([], DECISION_AT, DAY, True) == (spec.STATE_NONE, ())


def test_precedence_unknown_time_beats_collection_gap():
    assert hold_state([_rec()], DECISION_AT, DAY, False)[0] == spec.STATE_UNKNOWN_TIME


# ---- candidate generator ------------------------------------------------------


def _bar(
    symbol,
    minute_offset,
    open_,
    high,
    low,
    close,
    volume=Decimal(100),
    value=Decimal(1000),
):
    start = datetime(DAY.year, DAY.month, DAY.day, 9, 0, tzinfo=KST) + timedelta(
        minutes=minute_offset
    )
    return MinuteBar(
        symbol=symbol,
        start_utc=start.astimezone(UTC),
        open=Decimal(open_),
        high=Decimal(high),
        low=Decimal(low),
        close=Decimal(close),
        volume=volume,
        value=value,
    )


def _opening(
    symbol, first_open, last_close, value=Decimal(1000), high_bump=Decimal("0.5")
):
    bars = []
    for minute in range(15):
        o = (
            Decimal(first_open)
            if minute == 0
            else Decimal(first_open) + Decimal(minute) / 10
        )
        c = Decimal(last_close) if minute == 14 else o
        bars.append(
            _bar(symbol, minute, o, max(o, c) + high_bump, min(o, c), c, value=value)
        )
    return bars


def test_incomplete_opening_window_is_flagged_not_scored():
    bars = _opening("000001", 100, 101)[:14]
    feats = compute_day_features(DAY, {"000001": bars})
    assert feats["000001"].status == spec.FILL_NO_FEATURES


def test_breakout_and_pullback_legs_split_by_relative_return():
    feats = compute_day_features(
        DAY,
        {
            "000001": _opening(
                "000001", 100, 110, value=Decimal(5000)
            ),  # strong, breaks out
            "000002": _opening(
                "000002", 100, 99, value=Decimal(4000)
            ),  # weak, pullback
            "000003": _opening("000003", 100, 100.2, value=Decimal(3000)),
        },
    )
    legs = select_candidates(feats, top_n=20)
    assert "000001" in legs[spec.LEG_BREAKOUT]
    assert "000002" in legs[spec.LEG_PULLBACK]
    assert "000002" not in legs[spec.LEG_BREAKOUT]


def test_fill_is_conservative_entry_high_and_exit_low():
    feats = compute_day_features(DAY, {"000001": _opening("000001", 100, 110)})
    f = feats["000001"]
    entry = [_bar("000001", 15, Decimal(110), Decimal(112), Decimal(109), Decimal(111))]
    next_day = DAY + timedelta(days=1)
    exit_bar = MinuteBar(
        symbol="000001",
        start_utc=datetime(
            next_day.year, next_day.month, next_day.day, 15, 19, tzinfo=KST
        ).astimezone(UTC),
        open=Decimal(120),
        high=Decimal(121),
        low=Decimal(118),
        close=Decimal(119),
        volume=Decimal(10),
        value=Decimal(1),
    )
    fill = fill_candidate(f, entry, [exit_bar])
    assert fill.state == spec.FILL_OK
    assert fill.entry == Decimal(112)
    assert fill.exit == Decimal(118)
    assert fill.net == Decimal(118) / Decimal(112) - 1 - spec.ROUND_TRIP_COST


def test_missing_or_zero_volume_bars_are_unfilled_not_zero():
    feats = compute_day_features(DAY, {"000001": _opening("000001", 100, 110)})
    zero_entry = [
        _bar(
            "000001",
            15,
            Decimal(110),
            Decimal(112),
            Decimal(109),
            Decimal(111),
            volume=Decimal(0),
        )
    ]
    assert (
        fill_candidate(feats["000001"], zero_entry, []).state == spec.FILL_NO_ENTRY_BAR
    )
    assert fill_candidate(feats["000001"], [], []).state == spec.FILL_NO_ENTRY_BAR
