"""hk 7360: pure rules of the US premarket forward record (no DB, no network)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from app.services.us_premarket_forward import rules

pytestmark = pytest.mark.unit

DAY = date(2026, 11, 30)  # Monday, EST (UTC-5)
DECISION = datetime(2026, 11, 30, 13, 0, tzinfo=UTC)  # 08:00 ET
WINDOW_START = datetime(2026, 11, 27, 18, 0, tzinfo=UTC)  # previous 13:00 ET close


def _fact(**overrides: object) -> rules.EventFact:
    base: dict[str, object] = {
        "provider": rules.EVENT_BENZINGA_EARNINGS,
        "source_event_id": "bz-1",
        "symbol": "AAPL",
        "known_at": datetime(2026, 11, 30, 12, 0, tzinfo=UTC),  # 07:00 ET
        "first_received_at": datetime(2026, 11, 30, 12, 5, tzinfo=UTC),
        "revised_after_decision": False,
    }
    base.update(overrides)
    return rules.EventFact(**base)  # type: ignore[arg-type]


def _candidate(score: str | None) -> rules.Candidate:
    return rules.Candidate(
        symbol="AAPL",
        score_pct=None if score is None else Decimal(score),
        score_source=rules.SCORE_SOURCE_MOMENTUM if score is not None else None,
        score_observed_at=DECISION if score is not None else None,
        sources=("alpaca_screener",),
    )


# ---- clock and identity ----------------------------------------------------


def test_decision_slots_are_et_clock_times_in_utc() -> None:
    assert rules.decision_at(DAY, "pre") == DECISION
    assert rules.decision_at(DAY, "regular") == datetime(
        2026, 11, 30, 14, 35, tzinfo=UTC
    )
    assert rules.decision_at(DAY, "post") == datetime(2026, 11, 30, 21, 5, tzinfo=UTC)


def test_decision_slot_follows_daylight_saving() -> None:
    summer = date(2026, 7, 6)
    assert rules.decision_at(summer, "pre") == datetime(2026, 7, 6, 12, 0, tzinfo=UTC)


def test_signal_id_is_stable_and_separates_arms_and_times() -> None:
    a1 = rules.signal_id(decision=DECISION, symbol="AAPL", arm="A")
    a2 = rules.signal_id(decision=DECISION, symbol="AAPL", arm="A")
    b = rules.signal_id(decision=DECISION, symbol="AAPL", arm="B")
    later = rules.signal_id(
        decision=DECISION + timedelta(minutes=1), symbol="AAPL", arm="A"
    )
    other_version = rules.signal_id(
        decision=DECISION, symbol="AAPL", arm="A", version="other"
    )
    assert a1 == a2
    assert len({a1, b, later, other_version}) == 4


def test_rule_hash_changes_when_a_pinned_value_changes(monkeypatch) -> None:
    before = rules._rule_payload()
    monkeypatch.setattr(rules, "THETA_PCT", Decimal("6.00"))
    after = rules._rule_payload()
    assert before != after


def test_segment_end_uses_regular_open_for_pre_and_close_for_regular() -> None:
    open_, close = (
        datetime(2026, 11, 30, 14, 30, tzinfo=UTC),
        datetime(2026, 11, 30, 21, 0, tzinfo=UTC),
    )
    assert (
        rules.segment_end(DAY, "US_PRE", regular_open=open_, regular_close=close)
        == open_
    )
    assert (
        rules.segment_end(DAY, "US_REGULAR", regular_open=open_, regular_close=close)
        == close
    )
    assert rules.segment_end(
        DAY, "US_POST", regular_open=open_, regular_close=close
    ) == datetime(2026, 12, 1, 1, 0, tzinfo=UTC)  # 20:00 ET
    assert (
        rules.segment_end(DAY, "US_PRE", regular_open=None, regular_close=close) is None
    )


# ---- event usability -------------------------------------------------------


def test_usable_event_inside_the_window_is_usable() -> None:
    assert (
        rules.usable_event(_fact(), decision=DECISION, window_start=WINDOW_START)
        is None
    )


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"known_at": None}, "release_time_unknown"),
        (
            {"known_at": datetime(2026, 11, 30, 14, 0, tzinfo=UTC)},
            "released_after_decision",
        ),
        (
            {"known_at": datetime(2026, 11, 27, 17, 0, tzinfo=UTC)},
            "released_before_window",
        ),
        ({"first_received_at": None}, "receipt_unknown"),
        (
            {"first_received_at": datetime(2026, 11, 30, 14, 0, tzinfo=UTC)},
            "received_after_decision",
        ),
        ({"revised_after_decision": True}, "revised_after_decision"),
    ],
)
def test_usable_event_closed_reasons(overrides: dict, reason: str) -> None:
    fact = _fact(**overrides)
    assert (
        rules.usable_event(fact, decision=DECISION, window_start=WINDOW_START) == reason
    )


def test_a_correction_before_the_decision_keeps_its_event_usable() -> None:
    # A revision observed before the decision is already in the stored row, so the
    # event is usable; only a revision observed after the decision blocks it.
    fact = _fact(revised_after_decision=False)
    assert (
        rules.usable_event(fact, decision=DECISION, window_start=WINDOW_START) is None
    )


# ---- arm decisions ---------------------------------------------------------


def test_arm_a_enters_on_price_alone_and_b_needs_a_usable_event() -> None:
    decided = rules.decide_candidate(
        _candidate("6.00"), [], decision=DECISION, window_start=WINDOW_START
    )
    by_arm = {a.arm: a for a in decided.arms}
    assert by_arm["A"].entered is True  # 6 >= 5 on price alone
    assert by_arm["A"].reason == rules.REASON_ENTERED
    assert by_arm["B"].entered is False  # the same price, but no usable event
    assert by_arm["B"].reason == rules.REASON_NO_USABLE_EVENT


def test_arm_a_and_b_enter_when_price_and_event_both_pass() -> None:
    decided = rules.decide_candidate(
        _candidate("6.00"), [_fact()], decision=DECISION, window_start=WINDOW_START
    )
    by_arm = {a.arm: a for a in decided.arms}
    assert by_arm["A"].entered is True
    assert by_arm["B"].entered is True
    assert len(decided.usable_event_facts) == 1


def test_price_below_threshold_enters_nothing() -> None:
    decided = rules.decide_candidate(
        _candidate("4.99"), [_fact()], decision=DECISION, window_start=WINDOW_START
    )
    assert all(not a.entered for a in decided.arms)
    assert {a.reason for a in decided.arms} == {rules.REASON_BELOW_THRESHOLD}


def test_missing_price_score_is_never_an_entry() -> None:
    decided = rules.decide_candidate(
        _candidate(None), [_fact()], decision=DECISION, window_start=WINDOW_START
    )
    assert all(not a.entered for a in decided.arms)
    assert {a.reason for a in decided.arms} == {rules.REASON_NO_PRICE_SCORE}


def test_arm_c_is_absent_until_its_threshold_is_calibrated() -> None:
    decided = rules.decide_candidate(
        _candidate("9.00"), [_fact()], decision=DECISION, window_start=WINDOW_START
    )
    assert "C" not in {a.arm for a in decided.arms}


def test_arm_c_uses_its_own_threshold_once_set(monkeypatch) -> None:
    monkeypatch.setattr(rules, "ARM_C_THRESHOLD_PCT", Decimal("9.00"))
    below = rules.decide_candidate(
        _candidate("6.00"), [_fact()], decision=DECISION, window_start=WINDOW_START
    )
    above = rules.decide_candidate(
        _candidate("9.50"), [_fact()], decision=DECISION, window_start=WINDOW_START
    )
    assert {a.arm: a.entered for a in below.arms} == {"A": True, "B": True, "C": False}
    assert {a.arm: a.entered for a in above.arms} == {"A": True, "B": True, "C": True}


def test_other_symbols_facts_never_count_for_a_candidate() -> None:
    decided = rules.decide_candidate(
        _candidate("6.00"),
        [_fact(symbol="MSFT")],
        decision=DECISION,
        window_start=WINDOW_START,
    )
    assert decided.usable_event_facts == ()


# ---- entry bars ------------------------------------------------------------


def _bar(
    start: datetime,
    *,
    venue: str = "NASD",
    segment: str = "US_PRE",
    close: str = "100",
    retrieved: datetime | None = None,
) -> rules.Bar:
    return rules.Bar(
        symbol="AAPL",
        start=start,
        venue=venue,
        segment=segment,
        close=Decimal(close),
        retrieved_at=retrieved or start + timedelta(minutes=1),
    )


def test_entry_is_the_last_completed_bar_of_the_same_segment() -> None:
    bars = [
        _bar(DECISION - timedelta(minutes=2), close="101"),
        _bar(DECISION - timedelta(minutes=1), close="102"),
    ]
    entry = rules.select_entry_bar(bars, decision=DECISION, segment="US_PRE")
    assert entry is not None
    assert entry.close == Decimal("102")
    assert entry.start == DECISION - timedelta(minutes=1)


def test_forming_bar_and_other_segment_are_not_entries() -> None:
    bars = [
        _bar(DECISION, close="105"),  # starts at the decision: still forming
        _bar(DECISION - timedelta(minutes=2), segment="US_REGULAR", close="107"),
    ]
    assert rules.select_entry_bar(bars, decision=DECISION, segment="US_PRE") is None


def test_stale_bar_and_late_receipt_are_not_entries() -> None:
    stale = _bar(DECISION - timedelta(minutes=30), close="99")
    late = _bar(
        DECISION - timedelta(minutes=2),
        close="98",
        retrieved=DECISION + timedelta(seconds=5),
    )
    assert (
        rules.select_entry_bar([stale, late], decision=DECISION, segment="US_PRE")
        is None
    )


def test_entry_venue_tie_breaks_by_venue_name() -> None:
    same = DECISION - timedelta(minutes=1)
    bars = [_bar(same, venue="NYSE", close="10"), _bar(same, venue="AMEX", close="11")]
    entry = rules.select_entry_bar(bars, decision=DECISION, segment="US_PRE")
    assert entry is not None and entry.venue == "AMEX"


# ---- outcomes --------------------------------------------------------------


def _regular_bars(
    start: datetime, minutes: int, *, venue: str = "NASD"
) -> list[rules.Bar]:
    return [
        rules.Bar(
            symbol="AAPL",
            start=start + timedelta(minutes=i),
            venue=venue,
            segment="US_REGULAR",
            close=Decimal(100 + i),
            retrieved_at=start,
        )
        for i in range(minutes)
    ]


REG_DECISION = datetime(2026, 11, 30, 14, 35, tzinfo=UTC)
REG_END = datetime(2026, 11, 30, 21, 0, tzinfo=UTC)
REG_ENTRY = rules.EntryBar(
    venue="NASD", start=REG_DECISION - timedelta(minutes=1), close=Decimal("100")
)


def test_five_minute_label_uses_the_bar_ending_at_decision_plus_horizon() -> None:
    bars = _regular_bars(REG_DECISION - timedelta(minutes=1), 10)
    label = rules.compute_label(
        bars=bars,
        entry=REG_ENTRY,
        segment="US_REGULAR",
        decision=REG_DECISION,
        horizon="5m",
        segment_end_at=REG_END,
    )
    assert label.status == "measured"
    # bars start one minute before the decision; the bar ending at decision+5 starts
    # at decision+4 and closes at 105 (the bar at index 5).
    expected_exit = REG_DECISION + timedelta(minutes=4)
    assert label.exit_bar_at == expected_exit
    assert label.return_rate == Decimal("105") / Decimal("100") - 1


def test_horizon_crossing_the_segment_end_is_never_a_value() -> None:
    pre_decision = datetime(2026, 11, 30, 13, 0, tzinfo=UTC)
    pre_end = datetime(2026, 11, 30, 14, 30, tzinfo=UTC)
    label = rules.compute_label(
        bars=[],
        entry=rules.EntryBar(
            venue="NASD", start=pre_decision - timedelta(minutes=1), close=Decimal(1)
        ),
        segment="US_PRE",
        decision=pre_decision,
        horizon="120m",
        segment_end_at=pre_end,
    )
    assert label.status == "unmeasured"
    assert label.reason == "window_crosses_session_end"
    assert label.return_rate is None


def test_session_close_label_uses_the_last_bar_of_the_segment() -> None:
    pre_decision = datetime(2026, 11, 30, 13, 0, tzinfo=UTC)
    pre_end = datetime(2026, 11, 30, 14, 30, tzinfo=UTC)
    bars = [
        rules.Bar(
            symbol="AAPL",
            start=pre_end - timedelta(minutes=1),
            venue="NASD",
            segment="US_PRE",
            close=Decimal("110"),
            retrieved_at=pre_end,
        )
    ]
    label = rules.compute_label(
        bars=bars,
        entry=rules.EntryBar(
            venue="NASD",
            start=pre_decision - timedelta(minutes=1),
            close=Decimal("100"),
        ),
        segment="US_PRE",
        decision=pre_decision,
        horizon=rules.HORIZON_SESSION_CLOSE,
        segment_end_at=pre_end,
    )
    assert label.status == "measured"
    assert label.return_rate == Decimal("0.10")


def test_label_reads_only_the_entry_venue_and_segment() -> None:
    bars = _regular_bars(REG_DECISION - timedelta(minutes=1), 10, venue="NYSE")
    label = rules.compute_label(
        bars=bars,
        entry=REG_ENTRY,  # entry venue NASD
        segment="US_REGULAR",
        decision=REG_DECISION,
        horizon="5m",
        segment_end_at=REG_END,
    )
    assert label.status == "unmeasured"
    assert label.reason == "exit_bar_missing"


def test_missing_entry_is_unmeasured_not_zero() -> None:
    label = rules.compute_label(
        bars=[],
        entry=None,
        segment="US_REGULAR",
        decision=REG_DECISION,
        horizon="30m",
        segment_end_at=REG_END,
    )
    assert label.status == "unmeasured"
    assert label.reason == rules.ENTRY_NO_BAR
    assert label.return_rate is None


def test_unknown_calendar_is_unmeasured() -> None:
    label = rules.compute_label(
        bars=[],
        entry=REG_ENTRY,
        segment="US_REGULAR",
        decision=REG_DECISION,
        horizon="5m",
        segment_end_at=None,
    )
    assert label.reason == "calendar_unknown"


def test_pinned_constants_cover_the_contract_slots_and_arms() -> None:
    assert rules.SLOTS == ("pre", "regular", "post")
    assert set(rules.SLOT_SEGMENT.values()) == {"US_PRE", "US_REGULAR", "US_POST"}
    assert rules.ARMS == ("A", "B", "C")
    assert rules.HORIZONS == ("5m", "30m", "120m", "session_close")
    assert rules.BENZINGA_REACTION_SOURCES == {"benzinga_pro", "benzinga_market_movers"}
