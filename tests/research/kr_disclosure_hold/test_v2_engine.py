"""KR disclosure-HOLD v2 (daily bars): hold states, candidates, fills, arms, verdict.

Synthetic inputs only; no database, no network. The verdict cases use hand-built
candidates whose outcome is worked out in the comments.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from research.kr_disclosure_hold import v2_spec as spec
from research.kr_disclosure_hold.events import Receipt
from research.kr_disclosure_hold.v2_engine import (
    Candidate,
    DailyBar,
    DayDiagnostics,
    Fill,
    V2Inputs,
    arms_for,
    build_candidates,
    day_features,
    fill_candidate,
    hold_state,
    hold_window_days,
    leg_horizon_report,
    open_instant,
    receipt_state,
    run_study,
)


def _weekdays(start: date, count: int) -> list[date]:
    out: list[date] = []
    day = start
    while len(out) < count:
        if day.weekday() < 5:
            out.append(day)
        day += timedelta(days=1)
    return out


def _bar(
    symbol: str,
    session: date,
    close: str,
    value: str = "1000000",
    open_: str | None = None,
    volume: str = "10",
) -> DailyBar:
    o = Decimal(open_ if open_ is not None else close)
    return DailyBar(
        symbol, session, o, o, o, Decimal(close), Decimal(volume), Decimal(value)
    )


def _receipt(
    event: date,
    first: datetime | None,
    receipt_at: datetime | None = None,
    kind: str = "rights_issue",
) -> Receipt:
    return Receipt(
        kind,
        event,
        receipt_at,
        "minute" if receipt_at else "date",
        first.astimezone(UTC) if first else None,
        "published_at" if receipt_at else "date_only",
    )


# ---- hold window and states -------------------------------------------------------


def test_hold_window_is_the_five_sessions_before_the_day_not_the_day_itself():
    sessions = _weekdays(date(2026, 3, 2), 12)
    window = hold_window_days(sessions, sessions[7])
    assert window == tuple(sessions[2:7])
    assert sessions[7] not in window
    assert hold_window_days(sessions, sessions[4]) is None  # lookback too short


def test_disclosure_first_held_before_the_open_is_held():
    open_at = open_instant(date(2026, 3, 10))
    first = datetime(2026, 3, 9, 16, 0, tzinfo=UTC)  # 01:00 KST on the decision day
    assert receipt_state(_receipt(date(2026, 3, 9), first), open_at) == spec.STATE_HELD


def test_disclosure_first_ingested_after_the_open_is_late_ingest():
    open_at = open_instant(date(2026, 3, 10))
    first = datetime(2026, 3, 10, 1, 0, tzinfo=UTC)  # 10:00 KST, after the open
    assert (
        receipt_state(_receipt(date(2026, 3, 9), first), open_at)
        == spec.STATE_LATE_INGEST
    )


def test_disclosure_without_first_ingest_time_is_unknown_not_held():
    open_at = open_instant(date(2026, 3, 10))
    receipt = _receipt(
        date(2026, 3, 9), None, receipt_at=datetime(2026, 3, 9, 1, 0, tzinfo=UTC)
    )
    assert receipt_state(receipt, open_at) == spec.STATE_UNKNOWN_TIME


def test_receipt_time_later_than_first_ingest_is_the_availability():
    # max(receipt time, first ingest): a row first seen before a later receipt time
    # is only available at that receipt time.
    open_at = open_instant(date(2026, 3, 10))
    first = datetime(2026, 3, 9, 1, 0, tzinfo=UTC)
    late_receipt = datetime(2026, 3, 10, 1, 0, tzinfo=UTC)  # after the open
    assert (
        receipt_state(_receipt(date(2026, 3, 9), first, late_receipt), open_at)
        == spec.STATE_LATE_INGEST
    )


def test_precedence_held_over_unknown_over_late():
    open_at = open_instant(date(2026, 3, 10))
    held = _receipt(date(2026, 3, 9), datetime(2026, 3, 9, 1, 0, tzinfo=UTC))
    unknown = _receipt(date(2026, 3, 8), None)
    late = _receipt(
        date(2026, 3, 6),
        datetime(2026, 3, 10, 2, 0, tzinfo=UTC),
        kind="convertible_bond",
    )
    assert hold_state([held, unknown, late], open_at) == (
        spec.STATE_HELD,
        ("rights_issue",),
    )
    assert hold_state([unknown, late], open_at) == (spec.STATE_UNKNOWN_TIME, ())
    assert hold_state([late], open_at) == (spec.STATE_LATE_INGEST, ())
    assert hold_state([], open_at) == (spec.STATE_NONE, ())


# ---- candidates on D-1 ------------------------------------------------------------


def _universe(
    sessions: list[date], close_prev: dict[str, str], value_of: dict[str, str]
):
    """Bars for every session: flat 100 close, except the previous-session overrides."""
    bars: dict[date, dict[str, DailyBar]] = {}
    for day in sessions:
        bars[day] = {}
        for symbol in value_of:
            close = close_prev.get(symbol, "100") if day == sessions[-1] else "100"
            bars[day][symbol] = _bar(symbol, day, close, value=value_of[symbol])
    return bars


def test_breakout_needs_top_n_and_a_twenty_session_high_and_pullback_is_the_rest():
    sessions = _weekdays(date(2026, 1, 5), 30)
    day = sessions[-1]  # decision day; D-1 is sessions[-2]
    prev = sessions[-2]
    symbols = [f"{k:06d}" for k in range(25)]
    value_of = {s: str((100 - k) * 1_000_000) for k, s in enumerate(symbols)}
    bars = {
        d: {s: _bar(s, d, "100", value=value_of[s]) for s in symbols} for d in sessions
    }
    # 000000 is top-ranked by value, rose 20 percent on prev (open 100, close 120) and
    # closes above the 20-session high: breakout. Its return is above the median.
    bars[prev]["000000"] = _bar(
        "000000", prev, "120", value=value_of["000000"], open_="100"
    )
    diag = DayDiagnostics()
    feats = day_features(sessions, bars, day, diag)
    assert [f.symbol for f in feats[spec.LEG_BREAKOUT]] == ["000000"]
    # Pullback control: top-20 with rel <= 0; 000000 is above the median, so excluded.
    pullback = [f.symbol for f in feats[spec.LEG_PULLBACK]]
    assert "000000" not in pullback
    assert pullback == symbols[1:20]
    assert diag.incomplete_history == 0


def test_top_n_breakout_with_missing_lookback_close_is_counted_not_guessed():
    sessions = _weekdays(date(2026, 1, 5), 30)
    day = sessions[-1]
    prev = sessions[-2]
    value_of = {"000000": "9000000", "000001": "8000000"}
    bars = {
        d: {s: _bar(s, d, "100", value=value_of[s]) for s in value_of} for d in sessions
    }
    # Drop one lookback close of 000000: its 20-day high cannot be proven.
    del bars[sessions[-10]]["000000"]
    bars[prev]["000000"] = _bar("000000", prev, "150", value=value_of["000000"])
    diag = DayDiagnostics()
    feats = day_features(sessions, bars, day, diag)
    assert feats[spec.LEG_BREAKOUT] == []
    assert diag.incomplete_history == 1


def test_untraded_bar_is_not_a_filled_entry_and_missing_exit_is_named():
    sessions = _weekdays(date(2026, 1, 5), 12)
    day, exit_day = sessions[5], sessions[9]
    bars = {d: {"000000": _bar("000000", d, "100")} for d in sessions}
    bars[day]["000000"] = _bar("000000", day, "100", volume="0")
    assert (
        fill_candidate(sessions, bars, "000000", day, 0, Decimal("100")).state
        == spec.FILL_NO_ENTRY_BAR
    )
    bars[day]["000000"] = _bar("000000", day, "100")
    del bars[exit_day]["000000"]
    assert (
        fill_candidate(sessions, bars, "000000", day, 4, Decimal("100")).state
        == spec.FILL_NO_EXIT_BAR
    )
    ok = fill_candidate(sessions, bars, "000000", day, 0, Decimal("100"))
    assert ok.filled and ok.gross == Decimal(0)


def test_fill_entry_is_the_open_exit_the_close_at_the_horizon():
    sessions = _weekdays(date(2026, 1, 5), 12)
    day = sessions[5]
    bars = {d: {"000000": _bar("000000", d, "100")} for d in sessions}
    bars[day]["000000"] = _bar("000000", day, "110", open_="100")  # open 100, close 110
    bars[sessions[9]]["000000"] = _bar("000000", sessions[9], "120")
    f = fill_candidate(sessions, bars, "000000", day, 4, Decimal("95"))
    assert f.gross == Decimal("0.2")  # 120 / 100 - 1
    assert f.slippage == Decimal("100") / Decimal("95") - Decimal(1)


# ---- coverage and build -----------------------------------------------------------


def test_uncovered_decisions_are_counted_and_excluded_from_arms():
    sessions = _weekdays(date(2026, 1, 5), 60)
    value_of = {"000000": "9000000"}
    bars = {
        d: {"000000": _bar("000000", d, "100", value=value_of["000000"])}
        for d in sessions
    }
    bars[sessions[-2]]["000000"] = _bar(
        "000000", sessions[-2], "150", value=value_of["000000"]
    )
    # Only sessions from index 30 on have DART partitions; the window of index 32 is not covered.
    collected = frozenset(sessions[30:])
    inputs = V2Inputs(
        window_sessions=tuple(sessions[32:-6]),
        sessions_all=tuple(sessions),
        bars=bars,
        receipts={},
        collected_days=collected,
    )
    candidates, diag = build_candidates(inputs)
    states = {c.day: c.hold_state for c in candidates}
    assert diag.not_covered_days >= 1
    assert all(
        c.hold_state == spec.STATE_NOT_COVERED and not c.fills
        for c in candidates
        if c.day == sessions[32]
    )
    assert not any(
        c.filled(0) for c in candidates if c.hold_state == spec.STATE_NOT_COVERED
    )
    # A decision whose window is fully collected gets a real state (no disclosure here).
    assert states[sessions[40]] == spec.STATE_NONE


def test_held_disclosure_in_window_marks_the_candidate_held():
    sessions = _weekdays(date(2026, 1, 5), 60)
    day = sessions[40]
    bars = {d: {"000000": _bar("000000", d, "100", value="9000000")} for d in sessions}
    bars[sessions[39]]["000000"] = _bar("000000", sessions[39], "150", value="9000000")
    receipts = {
        "000000": [
            _receipt(
                sessions[38],
                datetime(2026, 2, 20, tzinfo=UTC),
                kind="bond_with_warrant",
            )
        ]
    }
    inputs = V2Inputs(
        window_sessions=(day,),
        sessions_all=tuple(sessions),
        bars=bars,
        receipts=receipts,
        collected_days=frozenset(sessions),
    )
    candidates, _ = build_candidates(inputs)
    breakout = [c for c in candidates if c.leg == spec.LEG_BREAKOUT]
    assert len(breakout) == 1
    assert breakout[0].hold_state == spec.STATE_HELD
    assert breakout[0].held_kinds == ("bond_with_warrant",)


# ---- arms -------------------------------------------------------------------------


def _cand(i: int, gross: str, held: bool, tv: str) -> Candidate:
    return Candidate(
        day=date(2026, 3, 2) + timedelta(days=i),
        symbol=f"{i:06d}",
        leg=spec.LEG_BREAKOUT,
        prev_value=Decimal(tv),
        hold_state=spec.STATE_HELD if held else spec.STATE_NONE,
        held_kinds=("rights_issue",) if held else (),
        fills={
            h: Fill(spec.FILL_OK, gross=Decimal(gross), slippage=Decimal(0))
            for h in spec.HORIZONS_SESSIONS
        },
    )


def test_b_removes_held_and_c_removes_the_same_number_lowest_value_per_year():
    held = [_cand(i, "0.1", True, "5000000") for i in range(2)]
    plain = [_cand(2 + i, "0.01", False, str(1000 - i)) for i in range(4)]
    arms = arms_for(held + plain, 4)
    assert [c.symbol for c in arms[spec.ARM_B]] == [c.symbol for c in plain]
    # C removes 2 lowest-value entries of the year: the two with the smallest tv.
    removed_tv = {str(c.prev_value) for c in plain} - {
        str(c.prev_value) for c in arms[spec.ARM_C]
    }
    assert removed_tv == {"997", "998"}


def test_verdict_pass_is_worked_out_by_hand():
    # 40 filled candidates. Held (10): eight at gross -0.20 and two at +0.50.
    # Non-held (30): gross 0.001..0.030 ascending; traded value falls with the index,
    # so C (remove the 10 lowest value) keeps the lowest-return non-held entries.
    held = [_cand(i, "-0.20", True, "5000000") for i in range(8)]
    held += [_cand(8 + i, "0.50", True, "5000000") for i in range(2)]
    plain = [
        _cand(10 + i, str(Decimal("0.001") * (i + 1)), False, str(1000 - i))
        for i in range(30)
    ]
    candidates = held + plain
    report = leg_horizon_report(
        spec.LEG_BREAKOUT, 4, candidates, sorted({c.day for c in candidates})
    )
    assert report["verdict"] == "PASS"
    assert report["skipped_by_kind"] == {"rights_issue": 10}


def test_verdict_fail_when_the_skipped_set_gained_on_balance():
    held = [
        _cand(i, "0.50", True, "5000000") for i in range(10)
    ]  # skipped sum positive
    plain = [_cand(10 + i, "0.01", False, str(1000 - i)) for i in range(30)]
    report = leg_horizon_report(
        spec.LEG_BREAKOUT, 4, held + plain, sorted({c.day for c in held + plain})
    )
    assert report["verdict"] == "FAIL"


def test_verdict_insufficient_on_small_sample_and_on_unknown_share():
    few = [_cand(i, "0.01", False, "1000") for i in range(20)]
    assert (
        leg_horizon_report(spec.LEG_BREAKOUT, 4, few, sorted({c.day for c in few}))[
            "verdict"
        ]
        == "INSUFFICIENT"
    )
    # 31 plain candidates, 10 of them unknown_time; 10 held so the skipped-set rule
    # is met. A = 41 filled, 10 unknown: 10/41 is about 24 percent, above 20 percent.
    plain = [_cand(i, "0.01", False, str(1000 - i)) for i in range(31)]
    unknown = [
        Candidate(
            c.day, c.symbol, c.leg, c.prev_value, spec.STATE_UNKNOWN_TIME, (), c.fills
        )
        if i < 10
        else c
        for i, c in enumerate(plain)
    ]
    held = [_cand(100 + i, "-0.01", True, "5000000") for i in range(10)]
    everything = unknown + held
    report = leg_horizon_report(
        spec.LEG_BREAKOUT, 4, everything, sorted({c.day for c in everything})
    )
    assert report["verdict"] == "INSUFFICIENT"


def test_costs_reduce_every_net_and_the_verdict_is_at_the_primary_cost():
    cands = [_cand(i, "0.01", False, str(1000 - i)) for i in range(35)]
    report = leg_horizon_report(
        spec.LEG_BREAKOUT, 4, cands, sorted({c.day for c in cands})
    )
    assert report["verdict_cost"] == "0.004"
    for cost, body in report["by_cost"].items():
        assert Decimal(body["arms"]["A_price_only"]["median_net"]) == Decimal(
            "0.01"
        ) - Decimal(cost)
    assert set(report["by_cost"]) == {"0", "0.002", "0.004"}


# ---- the study over the spec horizons ------------------------------------------


def test_spec_constants_are_the_pre_registered_literals():
    assert spec.TOP_N == 20
    assert spec.BREAKOUT_LOOKBACK_SESSIONS == 20
    assert spec.HOLD_SESSIONS == 5
    assert spec.HORIZONS_SESSIONS == (0, 4)
    assert spec.PRIMARY_COST == Decimal("0.004")
    assert spec.COST_LEVELS == (Decimal("0"), Decimal("0.002"), Decimal("0.004"))
    assert spec.MIN_FILLED_TRADES == 30 and spec.MIN_SKIPPED_TRADES == 10
    assert spec.MAX_UNKNOWN_SHARE == Decimal("0.20")
    assert spec.DESIGN_WINDOW == ("2026-01-19", "2026-06-30")
    assert spec.TEST_WINDOW == ("2026-07-01", "2026-11-27")


def test_run_study_is_json_serialisable_and_reports_every_leg_and_horizon():
    import json

    from research.kr_disclosure_hold.v2_run import _summary

    sessions = _weekdays(date(2026, 1, 5), 60)
    bars = {d: {"000000": _bar("000000", d, "100", value="9000000")} for d in sessions}
    inputs = V2Inputs(
        window_sessions=tuple(sessions[30:50]),
        sessions_all=tuple(sessions),
        bars=bars,
        receipts={},
        collected_days=frozenset(sessions),
    )
    study = run_study(inputs)
    json.dumps(study, default=str)
    assert set(study["legs"]) == {spec.LEG_BREAKOUT, spec.LEG_PULLBACK}
    for leg in study["legs"].values():
        assert set(leg) == {"0", "4"}
    assert study["diagnostics"]["not_covered_days"] == 0
    summary = _summary({"study": study})
    assert "breakout h=0" in summary and "pullback h=4" in summary
