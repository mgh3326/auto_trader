"""End-to-end glue on synthetic rows: assemble -> candidates -> arms -> report."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

from research.kr_disclosure_hold import spec
from research.kr_disclosure_hold.arms import hold_window, run_study
from research.kr_disclosure_hold.data import assemble
from research.kr_disclosure_hold.spec import KST


def _is_session(market: str, day: date) -> bool:
    return market == "kr" and day.weekday() < 5


def _kst(day: date, hh: int, mm: int) -> datetime:
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=KST).astimezone(UTC)


def _row(symbol, when, o, h, lo, c, v, val):
    return (
        symbol,
        when,
        Decimal(o),
        Decimal(h),
        Decimal(lo),
        Decimal(c),
        Decimal(v),
        Decimal(val),
    )


D12 = date(2026, 10, 12)  # Monday
D13 = date(2026, 10, 13)


def _opening_rows(symbol, day, first_open, last_close):
    rows = []
    for minute in range(15):
        when = _kst(day, 9, minute)
        o = first_open if minute == 0 else first_open
        c = last_close if minute == 14 else first_open
        rows.append(
            _row(symbol, when, o, max(o, c) + Decimal("0.5"), min(o, c), c, 100, 5000)
        )
    return rows


def _rows():
    bars = []
    bars += _opening_rows("000001", D12, Decimal(100), Decimal(110))  # breakout leg
    bars += _opening_rows("000002", D12, Decimal(100), Decimal(99))  # pullback leg
    # Entry bar on D12 at 09:15 and exit bar on D13 at 15:19.
    bars.append(_row("000001", _kst(D12, 9, 15), 110, 112, 109, 111, 100, 1000))
    bars.append(_row("000002", _kst(D12, 9, 15), 99, 100, 98, 99, 100, 1000))
    bars.append(_row("000001", _kst(D13, 15, 19), 120, 121, 118, 119, 100, 1000))
    bars.append(_row("000002", _kst(D13, 15, 19), 97, 98, 96, 97, 100, 1000))
    return bars


def test_end_to_end_marks_held_candidate_and_reports_both_legs():
    receipts = [
        {
            "symbol": "000001",
            "event_date": date(2026, 10, 9),  # prior Friday
            "published_at": None,
            "published_precision": "date",
            "first_received_at": _kst(date(2026, 10, 9), 19, 0),
            "title": "유상증자결정",
            "report_nm": "유상증자결정",
            "rcept_dt_text": "20261009",
        }
    ]
    partitions = [
        (d, "succeeded")
        for d in (
            date(2026, 10, 5),
            date(2026, 10, 6),
            date(2026, 10, 7),
            date(2026, 10, 8),
            date(2026, 10, 9),
            D12,
            D13,
        )
    ]
    loaded = assemble(
        window=(D12, D13),
        bars_rows=_rows(),
        receipt_rows=receipts,
        partition_rows=partitions,
        is_session=_is_session,
    )
    study = loaded.study
    assert study.window_sessions == (D12, D13)
    assert hold_window(study.sessions_all, D12) == (
        date(2026, 10, 5),
        date(2026, 10, 6),
        date(2026, 10, 7),
        date(2026, 10, 8),
        date(2026, 10, 9),
        D12,
    )

    report = run_study(study)
    rows = {(r["day"], r["symbol"]): r for r in report["candidate_rows"]}
    breakout = rows[(D12.isoformat(), "000001")]
    assert breakout["leg"] == spec.LEG_BREAKOUT
    assert breakout["hold_state"] == spec.STATE_HELD
    assert breakout["held_kinds"] == ["rights_issue"]
    assert breakout["fill_state"] == spec.FILL_OK
    assert (
        Decimal(breakout["net"])
        == Decimal(118) / Decimal(112) - 1 - spec.ROUND_TRIP_COST
    )  # exit = low
    pullback = rows[(D12.isoformat(), "000002")]
    assert pullback["leg"] == spec.LEG_PULLBACK
    assert pullback["hold_state"] == spec.STATE_NONE
    assert report["sessions_without_bars"] == []
    assert set(report["legs"]) == set(spec.LEGS)
    assert report["legs"][spec.LEG_BREAKOUT]["skipped"]["n"] == 1


def test_missing_partition_marks_absence_as_not_yet_collected():
    loaded = assemble(
        window=(D12, D12),
        bars_rows=_rows(),
        receipt_rows=[],
        partition_rows=[(D12, "pending")],
        is_session=_is_session,
    )
    report = run_study(loaded.study)
    states = {r["symbol"]: r["hold_state"] for r in report["candidate_rows"]}
    assert states["000001"] == spec.STATE_NOT_COLLECTED
    assert states["000002"] == spec.STATE_NOT_COLLECTED
