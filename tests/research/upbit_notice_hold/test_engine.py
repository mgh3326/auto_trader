from datetime import UTC, datetime
from decimal import Decimal

import pytest

from research.upbit_notice_hold.engine import (
    Candidate,
    CoverageWindow,
    Notice,
    classify_notice_state,
    evaluate,
)


def ts(day: int, hour: int = 0) -> datetime:
    return datetime(2024, 2, day, hour, tzinfo=UTC)


def notice(kind: str, *, provider_day: int, received_day: int, key: str) -> Notice:
    return Notice(
        symbol="AAA",
        kind=kind,
        provider_at=ts(provider_day),
        first_received_at=ts(received_day),
        source="upbit_notice",
        source_event_id=key,
    )


def test_hold_requires_provider_and_first_receipt_before_decision():
    known = notice("warning_designation", provider_day=2, received_day=3, key="n1")
    late_receipt = notice(
        "warning_designation", provider_day=2, received_day=5, key="n2"
    )

    assert classify_notice_state(
        symbol="AAA",
        decision_at=ts(4),
        collector_start_at=ts(1),
        notices=[known],
        coverage_windows=[CoverageWindow(ts(1), ts(5))],
    ) == ("active_notice", "warning_designation", "notice:warning_designation")
    assert (
        classify_notice_state(
            symbol="AAA",
            decision_at=ts(4),
            collector_start_at=ts(1),
            notices=[late_receipt],
        )[0]
        == "not_collected"
    )
    assert (
        classify_notice_state(
            symbol="AAA",
            decision_at=ts(4),
            collector_start_at=ts(1),
            notices=[known],
        )[0]
        == "not_collected"
    )
    assert (
        classify_notice_state(
            symbol="AAA",
            decision_at=ts(4),
            collector_start_at=ts(1),
            notices=[],
            coverage_windows=[CoverageWindow(ts(1), ts(5))],
        )[0]
        == "no_notice"
    )


def test_warning_and_deposit_hold_clear_independently():
    notices = [
        notice("warning_designation", provider_day=1, received_day=1, key="w1"),
        notice("deposit_withdrawal_suspend", provider_day=2, received_day=2, key="d1"),
        notice("warning_release", provider_day=3, received_day=3, key="w2"),
    ]
    state = classify_notice_state(
        symbol="AAA",
        decision_at=ts(4),
        collector_start_at=ts(1),
        notices=notices,
        coverage_windows=[CoverageWindow(ts(1), ts(5))],
    )
    assert state == (
        "active_notice",
        "deposit_withdrawal_suspend",
        "notice:deposit_withdrawal_suspend",
    )


def test_revision_is_not_available_before_its_observation_time():
    original = notice("warning_designation", provider_day=1, received_day=1, key="w1")
    revision = Notice(
        symbol="AAA",
        kind="warning_release",
        provider_at=ts(3),
        first_received_at=ts(1),
        source="upbit_notice",
        source_event_id="w1",
        revision_observed_at=ts(5),
    )
    kwargs = {
        "symbol": "AAA",
        "collector_start_at": ts(1),
        "notices": [original, revision],
        "coverage_windows": [CoverageWindow(ts(1), ts(6))],
    }
    assert classify_notice_state(decision_at=ts(4), **kwargs)[0] == "active_notice"
    assert classify_notice_state(decision_at=ts(5), **kwargs)[0] == "no_notice"


def test_latest_non_release_revision_replaces_prior_warning_version():
    original = notice("warning_designation", provider_day=1, received_day=1, key="w1")
    revision = Notice(
        symbol="AAA",
        kind="other",
        provider_at=ts(2),
        first_received_at=ts(1),
        source="upbit_notice",
        source_event_id="w1",
        revision_observed_at=ts(3),
    )
    kwargs = {
        "symbol": "AAA",
        "collector_start_at": ts(1),
        "notices": [original, revision],
        "coverage_windows": [CoverageWindow(ts(1), ts(5))],
    }
    assert classify_notice_state(decision_at=ts(2), **kwargs)[0] == "active_notice"
    assert classify_notice_state(decision_at=ts(4), **kwargs) == (
        "no_notice",
        None,
        None,
    )


def test_latest_revision_replaces_prior_symbol_attribution():
    original = notice("warning_designation", provider_day=1, received_day=1, key="w1")
    revision = Notice(
        symbol="BBB",
        kind="warning_designation",
        provider_at=ts(2),
        first_received_at=ts(1),
        source="upbit_notice",
        source_event_id="w1",
        revision_observed_at=ts(3),
    )
    kwargs = {
        "symbol": "AAA",
        "collector_start_at": ts(1),
        "notices": [original, revision],
        "coverage_windows": [CoverageWindow(ts(1), ts(5))],
    }
    assert classify_notice_state(decision_at=ts(2), **kwargs)[0] == "active_notice"
    assert classify_notice_state(decision_at=ts(4), **kwargs) == (
        "no_notice",
        None,
        None,
    )


def test_before_collector_start_is_not_yet_collected_and_stale_snapshot_is_unknown():
    assert (
        classify_notice_state(
            symbol="AAA",
            decision_at=ts(1),
            collector_start_at=ts(2),
            notices=[],
        )[0]
        == "not_yet_collected"
    )
    assert (
        classify_notice_state(
            symbol="AAA",
            decision_at=ts(5),
            collector_start_at=ts(1),
            notices=[],
            market_event_state="stale",
            market_event_observed_at=ts(1),
        )[0]
        == "unknown"
    )
    assert (
        classify_notice_state(
            symbol="AAA",
            decision_at=ts(5, 2),
            collector_start_at=ts(1),
            notices=[],
            market_event_state="warning",
            market_event_observed_at=ts(5),
        )[0]
        == "unknown"
    )
    assert (
        classify_notice_state(
            symbol="AAA",
            decision_at=ts(5),
            collector_start_at=ts(1),
            notices=[],
            market_event_state="warning",
            market_event_observed_at=ts(5),
        )[0]
        == "not_collected"
    )


def test_fresh_market_event_risk_state_is_usable_inside_complete_coverage():
    assert classify_notice_state(
        symbol="AAA",
        decision_at=ts(5),
        collector_start_at=ts(1),
        notices=[],
        market_event_state="warning",
        market_event_observed_at=ts(5),
        coverage_windows=[CoverageWindow(ts(1), ts(6))],
    ) == ("active_notice", "market_event_warning", "market_event:warning")


def test_evaluation_separates_avoided_losses_missed_gains_and_unknown_rows():
    candidates = [
        Candidate(
            "a",
            "AAA",
            ts(4),
            "A_breakout",
            "cfg",
            Decimal("-0.10"),
            4,
            matched_price_control=False,
        ),
        Candidate(
            "b",
            "BBB",
            ts(4),
            "A_breakout",
            "cfg",
            Decimal("0.06"),
            4,
            matched_price_control=True,
        ),
        Candidate(
            "c",
            "CCC",
            ts(1),
            "A_breakout",
            "cfg",
            Decimal("-0.20"),
            4,
            matched_price_control=False,
        ),
    ]
    notices = [notice("warning_designation", provider_day=2, received_day=3, key="n1")]
    result = evaluate(
        candidates,
        notices,
        collector_start_at=ts(2),
        coverage_windows=[CoverageWindow(ts(2), ts(6))],
    )

    assert result["hold_effect"] == {
        "held_candidates": 1,
        "losses_avoided": "0.10",
        "gains_missed": "0",
        "net_of_missed_gains": "0.10",
    }
    assert result["coverage"]["candidate_counts_by_state"] == {
        "active_notice": 1,
        "no_notice": 1,
        "not_yet_collected": 1,
    }
    assert result["arms"]["B_price_plus_notice_hold"]["entries"] == 1
    assert result["arms"]["C_matched_price_filter"]["entries"] == 1


def test_evaluation_refuses_to_invent_a_price_matched_control():
    candidate = Candidate("a", "AAA", ts(4), "A_breakout", "cfg", Decimal("0.01"), 4)
    with pytest.raises(ValueError, match="pre-registered matched_price_control"):
        evaluate([candidate], [], collector_start_at=ts(1))


def test_coverage_counts_judged_candidates_and_exclusions_consistently():
    candidates = [
        Candidate(
            "scored",
            "AAA",
            ts(4),
            "A",
            "cfg",
            Decimal("0.1"),
            1,
            matched_price_control=False,
        ),
        Candidate(
            "unknown",
            "BBB",
            ts(6),
            "A",
            "cfg",
            Decimal("0.2"),
            1,
            matched_price_control=False,
        ),
        Candidate(
            "pending", "CCC", ts(4), "A", "cfg", None, 1, matched_price_control=False
        ),
        Candidate(
            "preseen",
            "DDD",
            ts(4),
            "A",
            "cfg",
            Decimal("0.3"),
            1,
            matched_price_control=False,
            preseen_spike=True,
        ),
        Candidate(
            "not-signal",
            "EEE",
            ts(4),
            "A",
            "cfg",
            Decimal("0.4"),
            1,
            disposition="hold",
        ),
    ]
    result = evaluate(
        candidates,
        [],
        collector_start_at=ts(1),
        coverage_windows=[CoverageWindow(ts(1), ts(5))],
    )
    coverage = result["coverage"]
    assert coverage["judged_candidates"] == 3
    assert coverage["scored_candidates"] == 1
    assert coverage["excluded_unknown_or_uncollected"] == 1
    assert coverage["non_signal_excluded"] == 1
    assert coverage["pending_outcome_excluded"] == 1
    assert coverage["preseen_spike_excluded"] == 1
    assert (
        coverage["scored_candidates"]
        + coverage["excluded_unknown_or_uncollected"]
        + coverage["pending_outcome_excluded"]
        == coverage["judged_candidates"]
    )


def test_no_scored_candidates_returns_insufficient_evidence_without_arms():
    candidate = Candidate(
        "unknown",
        "AAA",
        ts(4),
        "A",
        "cfg",
        Decimal("0.1"),
        1,
        matched_price_control=False,
    )
    result = evaluate([candidate], [], collector_start_at=ts(1))
    assert result["status"] == "insufficient_evidence"
    assert result["reason"] == "no_scored_candidates"
    assert "arms" not in result
    assert "hold_effect" not in result


def test_naive_timestamps_are_rejected():
    with pytest.raises(ValueError, match="timezone-aware"):
        classify_notice_state(
            symbol="AAA",
            decision_at=datetime(2024, 2, 4),
            collector_start_at=ts(1),
            notices=[],
        )
