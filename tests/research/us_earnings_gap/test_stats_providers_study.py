"""Synthetic-fixture tests: statistics, provider table, and the whole study."""

from __future__ import annotations

from datetime import UTC, date, datetime, time

import pytest

from research.us_earnings_gap.events import benzinga_events, sec_events
from research.us_earnings_gap.providers import match_events
from research.us_earnings_gap.sessions import SessionAgg, et_instant
from research.us_earnings_gap.stats import (
    Trade,
    holm_adjust,
    net_return,
    select_event,
    select_matched_price,
    select_price_only,
    summarize,
    welch_difference,
)
from research.us_earnings_gap.study import run_study

THU, FRI, MON, TUE = (
    date(2024, 6, 6),
    date(2024, 6, 7),
    date(2024, 6, 10),
    date(2024, 6, 11),
)


def trade(symbol: str, day: date, gap: float, raw: float, held: bool = True) -> Trade:
    return Trade(symbol=symbol, day=day, gap=gap, raw_return=raw, gap_held=held)


# --- statistics ------------------------------------------------------------


def test_net_return_charges_round_trip_cost_once():
    assert net_return(0.01, 10) == pytest.approx(0.009)
    assert net_return(0.0, 25) == pytest.approx(-0.0025)


def test_summarize_reports_mean_median_hit_and_one_sided_p():
    trades = [trade("A", FRI, 0.04, r) for r in (0.02, 0.02, 0.02, -0.01)]
    s = summarize(trades, 0)
    assert s.n == 4
    assert s.mean_net == pytest.approx(0.0125)
    assert s.median_net == pytest.approx(0.02)
    assert s.hit_rate == pytest.approx(0.75)
    assert s.p_mean_gt_zero is not None and 0 < s.p_mean_gt_zero < 0.5


def test_summarize_empty_is_none_not_zero():
    s = summarize([], 10)
    assert s.n == 0 and s.mean_net is None and s.p_mean_gt_zero is None


def test_price_only_threshold_is_inclusive_and_uses_absolute_gap():
    trades = [
        trade("A", FRI, 0.03, 0.0),
        trade("B", FRI, -0.03, 0.0),
        trade("C", FRI, 0.029, 0.0),
    ]
    assert [t.symbol for t in select_price_only(trades, 0.03)] == ["A", "B"]


def test_event_policy_is_price_only_restricted_to_event_keys():
    trades = [trade("A", FRI, 0.05, 0.0), trade("B", FRI, 0.05, 0.0)]
    assert [t.symbol for t in select_event(trades, {("A", FRI)}, 0.03)] == ["A"]


def test_matched_price_takes_the_largest_gaps_per_year_in_the_same_count():
    trades = [
        trade("A", FRI, 0.04, 0.0),
        trade("B", FRI, -0.09, 0.0),
        trade("C", FRI, 0.06, 0.0),
        trade("D", date(2025, 1, 2), 0.05, 0.0),
    ]
    picked = select_matched_price(trades, {2024: 2, 2025: 1})
    assert sorted((t.symbol, t.year) for t in picked) == [
        ("B", 2024),
        ("C", 2024),
        ("D", 2025),
    ]


def test_welch_difference_is_left_minus_right():
    left = [trade("A", FRI, 0.0, r) for r in (0.03, 0.02, 0.04, 0.03)]
    right = [trade("B", FRI, 0.0, r) for r in (0.0, 0.01, -0.01, 0.0)]
    out = welch_difference(left, right, 0)
    assert out["diff"] == pytest.approx(0.03)
    assert 0 < out["p_two_sided"] < 0.2


def test_holm_adjust_matches_the_step_down_definition():
    # The family is every declared test (4 here), including the unavailable one.
    adjusted = holm_adjust({"a": 0.01, "b": 0.03, "c": 0.04, "d": None})
    assert adjusted["a"] == pytest.approx(0.04)
    assert adjusted["b"] == pytest.approx(0.09)
    assert adjusted["c"] == pytest.approx(0.09)
    assert adjusted["d"] is None


def test_holm_counts_unavailable_tests_in_the_declared_family():
    adjusted = holm_adjust({"a": 0.01, "b": 0.02, "c": None})
    # m = 3 declared tests, not 2 that produced a p-value.
    assert adjusted["a"] == pytest.approx(0.03)
    assert adjusted["b"] == pytest.approx(0.04)


def _bz(
    pid: str, symbol: str, d: date, known_hhmm: tuple[int, int] | None, seen: datetime
):
    from research.us_earnings_gap.events import EarningsEvent, classify_et_time

    known = et_instant(d, time(*known_hhmm)) if known_hhmm else None
    return EarningsEvent(
        provider="benzinga",
        symbol=symbol,
        provider_id=pid,
        event_date=d,
        known_at=known,
        reason=None if known else "time_unknown",
        time_class=classify_et_time(known) if known else "unknown",
        first_seen_at=seen,
        revisions=0,
    )


def _sec(pid: str, symbol: str, d: date, known_hhmm: tuple[int, int]):
    from research.us_earnings_gap.events import EarningsEvent, classify_et_time

    known = et_instant(d, time(*known_hhmm))
    return EarningsEvent(
        provider="sec_8k_2_02",
        symbol=symbol,
        provider_id=pid,
        event_date=d,
        known_at=known,
        reason=None,
        time_class=classify_et_time(known),
        first_seen_at=None,
        revisions=0,
    )


def test_match_is_one_to_one_nearest_within_tolerance():
    seen = datetime(2024, 6, 1, tzinfo=UTC)
    bz = [_bz("b1", "A", THU, (16, 0), seen), _bz("b2", "A", FRI, (16, 0), seen)]
    sec = [_sec("s1", "A", THU, (16, 5))]
    pairs = match_events(bz, sec)
    assert [(b.provider_id, s.provider_id) for b, s in pairs] == [("b1", "s1")]


def test_match_rejects_dates_beyond_tolerance():
    seen = datetime(2024, 6, 1, tzinfo=UTC)
    assert (
        match_events(
            [_bz("b1", "A", THU, (16, 0), seen)], [_sec("s1", "A", TUE, (16, 5))]
        )
        == []
    )


# --- whole study on a synthetic universe ------------------------------------


def _agg(symbol: str, day: date, open_price: float, exit_price: float) -> SessionAgg:
    return SessionAgg(
        symbol=symbol,
        day=day,
        open_price=open_price,
        open_ts=et_instant(day, time(9, 30)),
        exit_price=exit_price,
        last_ts=et_instant(day, time(15, 59)),
    )


def _universe() -> dict[tuple[str, date], SessionAgg]:
    rows = [
        # X: +5% gap on FRI, continues to 110.
        _agg("X", THU, 100, 100),
        _agg("X", FRI, 105, 110),
        _agg("X", MON, 110, 110),
        _agg("X", TUE, 110, 110),
        # Y: +4% gap on MON, fades to 51.
        _agg("Y", THU, 50, 50),
        _agg("Y", FRI, 50, 50),
        _agg("Y", MON, 52, 51),
        _agg("Y", TUE, 51, 51),
        # Z: -6% gap on TUE, falls further to 180.
        _agg("Z", THU, 200, 200),
        _agg("Z", FRI, 200, 200),
        _agg("Z", MON, 200, 200),
        _agg("Z", TUE, 188, 180),
        # W: flat everywhere.
        _agg("W", THU, 10, 10),
        _agg("W", FRI, 10, 10),
        _agg("W", MON, 10, 10),
        _agg("W", TUE, 10, 10),
    ]
    return {(r.symbol, r.day): r for r in rows}


def _benzinga_doc() -> dict:
    seen = "2024-06-01T12:00:00Z"
    return {
        "snapshots": [
            {
                "fetched_at": seen,
                "rows": [
                    {
                        "id": "x",
                        "ticker": "X",
                        "date": "2024-06-06",
                        "time": "16:00:00",
                    },  # -> FRI
                    {
                        "id": "y",
                        "ticker": "Y",
                        "date": "2024-06-10",
                        "time": "07:00:00",
                    },  # -> MON
                    {
                        "id": "z",
                        "ticker": "Z",
                        "date": "2024-06-11",
                        "time": "dmh",
                    },  # excluded
                ],
            }
        ]
    }


def _sec_doc() -> dict:
    return {
        "filings": [
            {
                "ticker": "X",
                "form": "8-K",
                "items": "2.02",
                "accessionNumber": "sx",
                "acceptanceDateTime": "2024-06-06T20:05:00.000Z",
            },  # Thu 16:05 ET -> FRI
            {
                "ticker": "Z",
                "form": "8-K",
                "items": "2.02",
                "accessionNumber": "sz",
                "acceptanceDateTime": "2024-06-11T14:00:00Z",
            },  # Tue 10:00 ET -> intraday
        ]
    }


def test_study_policies_have_the_counts_the_fixture_implies():
    report = run_study(
        _universe(),
        benzinga_events(_benzinga_doc()),
        sec_events(_sec_doc()),
        calendar_min_symbols=1,
    )
    assert report["calendar"] == {
        "sessions": 4,
        "first": "2024-06-06",
        "last": "2024-06-11",
    }
    assert (
        report["measured_symbol_sessions"] == 12
    )  # 4 symbols x 3 sessions with a prior session

    primary = report["policies"]["theta_03pct"]
    assert primary["A_price_only"]["trades"] == 3  # X-FRI, Y-MON, Z-TUE
    assert primary["B_price_event_sec"]["trades"] == 1  # X-FRI only
    assert primary["B_price_event_benzinga"]["trades"] == 2  # X-FRI, Y-MON
    assert primary["C_price_matched_sec_count"]["trades"] == 1
    assert primary["C_price_matched_benzinga_count"]["trades"] == 2

    providers = report["providers"]
    assert providers["usability_for_gap_sessions"]["sec"]["mapped_to_gap_session"] == 1
    assert providers["usability_for_gap_sessions"]["sec"]["unmapped_reasons"] == {
        "intraday_release": 1
    }
    assert (
        providers["usability_for_gap_sessions"]["benzinga"]["mapped_to_gap_session"]
        == 2
    )
    assert providers["usability_for_gap_sessions"]["benzinga"]["unmapped_reasons"] == {
        "dmh_intraday": 1
    }
    assert providers["agreement_on_matched_pairs"]["exact_event_date_share"] == 1.0


def test_study_b_is_a_subset_of_a_and_costs_are_applied_per_trade():
    report = run_study(
        _universe(),
        benzinga_events(_benzinga_doc()),
        sec_events(_sec_doc()),
        calendar_min_symbols=1,
    )
    primary = report["policies"]["theta_03pct"]
    a_mean_0 = primary["A_price_only"]["by_cost"]["0"]["summary"]["mean_net"]
    a_mean_10 = primary["A_price_only"]["by_cost"]["10"]["summary"]["mean_net"]
    assert a_mean_10 == pytest.approx(a_mean_0 - 0.0010)
    assert primary["B_price_event_sec"]["trades"] <= primary["A_price_only"]["trades"]


def test_study_tests_are_declared_with_holm_over_the_family():
    report = run_study(
        _universe(),
        benzinga_events(_benzinga_doc()),
        sec_events(_sec_doc()),
        calendar_min_symbols=1,
        min_primary_trades=1,
        max_unmeasured_share=1.0,
    )
    tests = report["tests_primary_theta"]
    assert tests["family_size"] == 5 * 3 + 2 * 3
    for row in tests["rows"].values():
        assert "p_holm" in row


def test_default_gate_withholds_primary_tests_below_100_trades():
    report = run_study(
        _universe(),
        benzinga_events(_benzinga_doc()),
        sec_events(_sec_doc()),
        calendar_min_symbols=1,
    )
    gate = report["primary_gate"]
    assert gate["alpha_claim"] == "no_claim"
    assert gate["b_price_event_sec_trades"] == 1
    assert any(r.startswith("insufficient_sample") for r in gate["reasons"])
    assert report["tests_primary_theta"] is None
    # Descriptive policy counts stay in the report, so the reader sees the sample.
    assert report["policies"]["theta_03pct"]["B_price_event_sec"]["trades"] == 1


def test_unmeasured_share_above_threshold_is_a_coverage_failure_and_withholds_tests():
    aggs = _universe()
    # X's release session FRI loses its 09:30 print: its event maps to a missing-bar session.
    del aggs[("X", FRI)]
    report = run_study(
        aggs,
        benzinga_events(_benzinga_doc()),
        sec_events(_sec_doc()),
        calendar_min_symbols=1,
        min_primary_trades=1,
    )
    sec_cov = report["primary_gate"]["coverage"]["sec"]
    assert sec_cov["unmeasured_missing_bars"] == 1
    assert sec_cov["denominator_events_in_gap_windows"] == 1
    assert sec_cov["status"] == "coverage_failure"
    assert report["primary_gate"]["alpha_claim"] == "no_claim"
    assert report["tests_primary_theta"] is None


def test_intraday_release_is_outside_the_coverage_denominator():
    report = run_study(
        _universe(),
        benzinga_events(_benzinga_doc()),
        sec_events(_sec_doc()),
        calendar_min_symbols=1,
    )
    # SEC Z is intraday (not a gap window) and must not enter the denominator.
    assert (
        report["primary_gate"]["coverage"]["sec"]["denominator_events_in_gap_windows"]
        == 1
    )
    assert report["primary_gate"]["coverage"]["sec"]["status"] == "ok"


def test_matching_is_one_to_one_per_symbol_so_a_shared_accession_matches_each_symbol():
    seen = datetime(2024, 6, 1, tzinfo=UTC)
    bz = [_bz("b-a", "A", THU, (16, 0), seen), _bz("b-b", "B", THU, (16, 0), seen)]
    sec = [_sec("0001", "A", THU, (16, 5)), _sec("0001", "B", THU, (16, 5))]
    pairs = match_events(bz, sec)
    assert sorted((b.symbol, s.symbol) for b, s in pairs) == [("A", "A"), ("B", "B")]


def test_lead_is_reported_as_a_lower_bound_key():
    from research.us_earnings_gap.providers import score_providers

    seen = datetime(2024, 6, 6, 19, 0, tzinfo=UTC)
    bz = [_bz("b1", "A", THU, (16, 0), seen)]
    sec = [_sec("s1", "A", THU, (16, 5))]
    table = score_providers(bz, sec, lambda e: (None, None))
    assert "lead_lower_bound" in table
    assert "lead_upper_bound" not in table
