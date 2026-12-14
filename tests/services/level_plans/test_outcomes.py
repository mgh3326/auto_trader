from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from app.services.level_plans import continuity, outcomes
from app.services.level_plans.outcomes import (
    COVERAGE_GAP,
    COVERAGE_UNPROVEN,
    Levels,
    Minute,
    OutcomeRow,
    aggregate,
    continuous_until,
    evaluate,
)

pytestmark = pytest.mark.unit
START = datetime(2026, 12, 1, tzinfo=UTC)
MINUTE = timedelta(minutes=1)
EXPIRY = START + 10 * MINUTE
LEVELS = Levels(Decimal(100), Decimal(110), Decimal(90), Decimal(95), EXPIRY)


def bar(index, low=99, high=106, close=101, *, volume=1, received_at=None):
    start = START + index * MINUTE
    return Minute(
        start,
        received_at or start + MINUTE,
        Decimal(low),
        Decimal(high),
        Decimal(close),
        Decimal(volume),
    )


@pytest.mark.parametrize(
    ("bars", "now", "outcome", "exit_reference"),
    [
        ([bar(0, low=85, high=120)], START + MINUTE, "pending", None),
        ([bar(0), bar(1, low=90)], EXPIRY, "stopped", 90),
        ([bar(0), bar(1, high=110), bar(2, low=85)], EXPIRY, "target_hit", 110),
        ([bar(0), bar(1, low=90, high=110)], EXPIRY, "ambiguous_same_bar", None),
        ([bar(0), bar(1, low=92, close=94)], EXPIRY, "invalidated", 94),
        ([bar(0), bar(1, close=105)], EXPIRY, "expired_open", 105),
        ([bar(0, low=101)], EXPIRY, "not_touched", None),
        ([bar(0, low=101)], START + MINUTE, "pending", None),
        ([], EXPIRY, "no_minute_bars", None),
        ([bar(0, volume=0), bar(1, low=101)], EXPIRY, "not_touched", None),
        ([bar(0, received_at=EXPIRY + MINUTE)], EXPIRY, "no_minute_bars", None),
        ([bar(-1), bar(0, low=101), bar(1)], START + MINUTE, "pending", None),
        ([bar(0), bar(9, close=105)], EXPIRY, "expired_open", 101),
    ],
)
def test_outcome_rules(bars, now, outcome, exit_reference):
    result = evaluate(
        LEVELS, bars, cutoff_at=START, evaluated_at=now, covered_until=EXPIRY
    )
    assert result.outcome == outcome
    assert result.exit_reference == exit_reference
    if exit_reference is not None:
        gross = Decimal(exit_reference) / 100 - 1
        assert result.gross_return == gross
        assert result.net_return_10bp == gross - Decimal("0.001")
        assert result.net_return_25bp == gross - Decimal("0.0025")
    else:
        assert result.gross_return is None


def test_touch_is_distinct_from_exit_and_excursions():
    result = evaluate(
        LEVELS,
        [bar(0, low=85, high=120), bar(1, low=97, high=110), bar(2, low=85)],
        cutoff_at=START,
        evaluated_at=EXPIRY,
        covered_until=EXPIRY,
    )
    assert result.touched_at == START
    assert result.touch_label == "touch, not a fill"
    assert result.entry_reference == Decimal(100)
    assert result.exit_at == START + MINUTE
    assert result.mfe_pct == Decimal(10)
    assert result.mae_pct == Decimal(-3)


def test_watch_reason_has_precedence():
    result = evaluate(
        None,
        [],
        cutoff_at=START,
        evaluated_at=EXPIRY,
        covered_until=None,
        watch_reason="missing_bars",
        unreconciled_close=True,
    )
    assert (result.outcome, result.reason) == ("not_evaluated", "missing_bars")


def test_unreconciled_close_is_excluded():
    result = evaluate(
        LEVELS,
        [bar(0)],
        cutoff_at=START,
        evaluated_at=EXPIRY,
        covered_until=None,
        unreconciled_close=True,
    )
    assert result.outcome == "excluded_unreconciled_close"


def test_aggregate_by_market_board_and_rank():
    def row(rank, bars, *, market="kr", board="buy"):
        result = evaluate(
            LEVELS, bars, cutoff_at=START, evaluated_at=EXPIRY, covered_until=EXPIRY
        )
        return OutcomeRow(
            **result.model_dump(),
            plan_id=rank or 0,
            market=market,
            board=board,
            rank=rank,
            symbol="123456",
            valid_until=EXPIRY,
            cutoff_at=START,
            mock_only=True,
            scoring_run_id=None,
        )

    target = [bar(0), bar(1, high=110)]
    never = [bar(0, low=101)]
    groups = {
        (g.market, g.board, g.rank_bucket): g
        for g in aggregate(
            [
                row(1, target),
                row(5, never),
                row(2, []),
                row(6, target),
                row(11, never),
                row(21, []),
                row(1, target, market="kr_nxt"),
                row(1, never, board="sell"),
                row(None, never),
            ]
        )
    }
    assert len(groups) == 6
    group = groups["kr", "buy", "1-5"]
    assert group.counts == {"target_hit": 1, "not_touched": 1, "no_minute_bars": 1}
    assert group.touch_rate == Decimal("0.5")
    assert group.target_first_rate == Decimal(1)
    assert group.mean_net_return_10bp == Decimal("0.099")
    assert group.mean_net_return_25bp == Decimal("0.0975")
    assert group.mean_mfe_pct == Decimal(10)
    assert group.mean_mae_pct == Decimal(-1)
    assert groups["kr", "buy", "21+"].touch_rate is None
    assert groups["kr", "buy", "11-20"].target_first_rate is None


def _evaluate(bars, *, now=EXPIRY, covered_until=EXPIRY):
    return evaluate(
        LEVELS,
        bars,
        cutoff_at=START,
        evaluated_at=now,
        covered_until=covered_until,
    )


@pytest.mark.parametrize(
    ("covered_until", "reason"),
    [
        (START + 7 * MINUTE, COVERAGE_GAP),
        (START, COVERAGE_GAP),
        (None, COVERAGE_UNPROVEN),
    ],
)
def test_expiry_needs_coverage_through_the_expiry(covered_until, reason):
    # Evaluated after expiry, but the collector is only proven up to
    # ``covered_until``: no minute proves the plan never touched or never exited.
    for bars in ([bar(0, low=101), bar(1, low=101)], [bar(0), bar(1, close=105)]):
        result = _evaluate(bars, covered_until=covered_until)
        assert (result.outcome, result.reason) == ("pending", reason)
        assert result.exit_at is None and result.gross_return is None


def test_expiry_is_terminal_once_coverage_reaches_it():
    assert _evaluate([bar(0, low=101)]).outcome == "not_touched"
    assert _evaluate([bar(0, low=101)], covered_until=EXPIRY + MINUTE).reason is None


def test_collector_gap_before_a_later_target_is_not_the_first_event():
    # The target at minute 6 sits behind an uncovered stretch that begins at
    # minute 3, where the stop may already have been hit.
    bars = [bar(0, low=99), bar(1), bar(6, high=120)]
    result = _evaluate(bars, covered_until=START + 3 * MINUTE)
    assert (result.outcome, result.reason) == ("pending", COVERAGE_GAP)
    assert result.touched_at == START
    assert result.exit_at is None and result.exit_reference is None


def test_an_event_inside_the_proven_stretch_stays_terminal():
    bars = [bar(0), bar(1, high=110), bar(6, low=80)]
    result = _evaluate(bars, covered_until=START + 3 * MINUTE)
    assert (result.outcome, result.reason) == ("target_hit", None)
    assert result.exit_at == START + MINUTE


def test_open_window_with_proof_has_no_reason():
    result = _evaluate(
        [bar(0, low=101)], now=START + 2 * MINUTE, covered_until=START + 2 * MINUTE
    )
    assert (result.outcome, result.reason) == ("pending", None)


def test_candle_received_after_the_evaluation_is_not_used():
    late = bar(1, high=120, received_at=EXPIRY + MINUTE)
    result = _evaluate([bar(0), late])
    assert result.outcome == "expired_open"


def test_unproven_provisional_rows_stay_out_of_rates_but_in_counts():
    def row(bars, covered_until):
        result = _evaluate(bars, covered_until=covered_until)
        return OutcomeRow(
            **result.model_dump(),
            plan_id=1,
            market="kr",
            board="buy",
            rank=1,
            symbol="123456",
            valid_until=EXPIRY,
            cutoff_at=START,
            mock_only=True,
            scoring_run_id=None,
        )

    [group] = aggregate(
        [
            row([bar(0), bar(1, high=110)], EXPIRY),
            row([bar(0, low=101)], START),
            row([bar(0)], START),
        ]
    )
    assert group.counts == {"target_hit": 1, "pending": 2}
    assert group.touch_rate == Decimal(1)
    assert group.target_first_rate == Decimal(1)
    assert group.mean_net_return_10bp == Decimal("0.099")
    assert group.mean_mfe_pct == Decimal(10)


KST = ZoneInfo("Asia/Seoul")
ET = ZoneInfo("America/New_York")


def _minutes(first, count):
    return {first + index * MINUTE for index in range(count)}


def test_kr_continuity_ends_at_the_first_absent_minute():
    open_ = datetime(2026, 12, 1, 9, 0, tzinfo=KST)  # a Tuesday session
    present = _minutes(open_, 30) - {open_ + 12 * MINUTE}
    end = open_ + 30 * MINUTE
    assert continuous_until("kr", open_, end, present) == open_ + 12 * MINUTE
    assert continuous_until("kr", open_, end, _minutes(open_, 30)) == end
    # Absent before the window start does not matter.
    start = open_ + 20 * MINUTE
    assert continuous_until("kr", start, end, present) == end


def test_kr_continuity_skips_closed_days_and_the_closing_auction():
    friday = datetime(2026, 11, 27, 15, 0, tzinfo=KST)
    monday_open = datetime(2026, 11, 30, 9, 0, tzinfo=KST)
    present = _minutes(friday, 20) | _minutes(monday_open, 10)
    end = monday_open + 10 * MINUTE
    # 15:20-15:30 (auction), the weekend and the pre-open stretch need no rows.
    assert continuous_until("kr", friday, end, present) == end
    assert (
        continuous_until("kr", friday, end, present - {monday_open + 3 * MINUTE})
        == monday_open + 3 * MINUTE
    )


def test_kr_nxt_continuity_uses_pre_and_after_windows_only():
    day = date(2026, 12, 1)
    pre = datetime.combine(day, time(8, 0), KST)
    after = datetime.combine(day, time(15, 40), KST)
    present = _minutes(pre, 50) | _minutes(after, 5)
    end = after + 5 * MINUTE
    assert continuous_until("kr_nxt", pre, end, present) == end
    assert continuous_until("kr_nxt", pre, end, present - {pre + 49 * MINUTE}) == (
        pre + 49 * MINUTE
    )
    assert continuous_until("kr_nxt", pre, end, set()) == pre


def test_us_continuity_uses_the_regular_session_with_its_early_close():
    open_ = datetime(2026, 12, 1, 9, 30, tzinfo=ET)
    end = open_ + 5 * MINUTE
    assert continuous_until("us", open_, end, _minutes(open_, 5)) == end
    assert continuous_until("us", open_, end, _minutes(open_, 5) - {open_}) == open_
    # The day after Thanksgiving closes at 13:00 ET: nothing is required after it.
    early = datetime(2026, 11, 27, 12, 55, tzinfo=ET)
    assert continuous_until("us", early, early + 30 * MINUTE, _minutes(early, 5)) == (
        early + 30 * MINUTE
    )


def test_calendar_unknown_date_is_a_gap():
    far = datetime(2099, 1, 5, 9, 0, tzinfo=KST)
    assert continuous_until("kr", far, far + 5 * MINUTE, _minutes(far, 5)) == far


def test_kr_windows_match_the_stored_session_segments():
    from app.services.research_candles.session_segment import session_segment_of

    day = date(2026, 12, 1)
    for market, venue, segments in (
        ("kr", "KRX", {"KRX_REGULAR"}),
        ("kr_nxt", "NTX", {"NXT_PRE", "NXT_POST"}),
    ):
        required = {
            datetime.combine(day, opens, KST) + index * MINUTE
            for opens, closes in continuity._KR_WINDOWS[market]
            for index in range(
                int(
                    (
                        datetime.combine(day, closes, KST)
                        - datetime.combine(day, opens, KST)
                    )
                    / MINUTE
                )
            )
        }
        assert required
        for minute in required:
            assert session_segment_of("kr", venue, minute) in segments


def test_upbit_receipt_is_the_later_of_ingest_and_page_receipt():
    expression = "greatest(c.ingested_at, coalesce(c.source_event_at, c.ingested_at))"
    sql = " ".join(outcomes._UPBIT_BARS.split())
    assert f"{expression} AS received_at" in sql
    assert f"AND {expression} <= :evaluated_at" in sql
    assert "c.ingested_at <= :evaluated_at" not in sql


def test_upbit_coverage_only_counts_ranges_completed_by_the_evaluation():
    sql = " ".join(str(outcomes._statement("upbit").text).split())
    assert "public.upbit_minute_collection_coverage" in sql
    assert "k.completed_at <= :evaluated_at" in sql
    assert "range_agg(" in sql


def test_open_plan_whose_proof_stops_short_of_the_evaluation_is_provisional():
    # One non-touching minute at 09:00, nothing for the next two, evaluated at
    # minute 3: the plan is open and no later minute exists, yet minutes 1 and 2
    # may have touched.
    now = START + 3 * MINUTE
    short = _evaluate([bar(0, low=101)], now=now, covered_until=START + MINUTE)
    assert (short.outcome, short.reason) == ("pending", COVERAGE_GAP)
    complete = _evaluate([bar(0, low=101)], now=now, covered_until=now)
    assert (complete.outcome, complete.reason) == ("pending", None)


def test_an_event_before_the_trailing_gap_stays_terminal():
    now = START + 3 * MINUTE
    result = _evaluate(
        [bar(0), bar(1, high=110)], now=now, covered_until=START + 2 * MINUTE
    )
    assert (result.outcome, result.reason) == ("target_hit", None)


def test_provisional_open_plan_stays_out_of_the_touch_rate():
    def row(bars, covered_until):
        result = _evaluate(bars, now=START + 3 * MINUTE, covered_until=covered_until)
        return OutcomeRow(
            **result.model_dump(),
            plan_id=1,
            market="kr",
            board="buy",
            rank=1,
            symbol="123456",
            valid_until=EXPIRY,
            cutoff_at=START,
            mock_only=True,
            scoring_run_id=None,
        )

    [group] = aggregate(
        [
            row([bar(0, low=101)], START + 3 * MINUTE),
            row([bar(0, low=101)], START + MINUTE),
        ]
    )
    assert group.counts == {"pending": 2}
    assert group.touch_rate == Decimal(0)


def test_the_outcome_cohort_leaves_reduce_rows_alone() -> None:
    """hk 8024: a held position's reduce row has no buy zone to touch."""
    cohort = " ".join(str(outcomes._COHORT).split())
    assert "p.side IS DISTINCT FROM 'reduce'" in cohort


def test_target_before_touch_keeps_first_target_when_no_entry_follows():
    result = _evaluate([bar(0, low=101, high=110), bar(1, low=102, high=120)])
    assert (result.outcome, result.target_first_at, result.touched_at) == (
        "target_before_touch",
        START,
        None,
    )
    assert result.if_not_cancelled.outcome == "not_touched"
    assert result.if_not_cancelled.touched_at is None
    assert result.if_not_cancelled.exit_at is None
    assert result.if_not_cancelled.gross_return is None


@pytest.mark.parametrize(
    ("exit_bar", "outcome", "gross", "net_10", "net_25"),
    [
        (bar(2, low=90), "stopped", "-0.1", "-0.101", "-0.1025"),
        (bar(2, high=110), "target_hit", "0.1", "0.099", "0.0975"),
    ],
)
def test_target_before_touch_keeps_the_late_entry_counterfactual(
    exit_bar, outcome, gross, net_10, net_25
):
    result = _evaluate(iter([bar(0, low=101, high=110), bar(1), exit_bar]))
    assert result.outcome == "target_before_touch"
    assert result.touched_at is result.exit_at is result.gross_return is None
    assert result.if_not_cancelled.model_dump(mode="json") == {
        "outcome": outcome,
        "reason": None,
        "touched_at": "2026-12-01T00:01:00Z",
        "exit_at": "2026-12-01T00:02:00Z",
        "gross_return": gross,
        "net_return": {"cost_10bp": net_10, "cost_25bp": net_25},
    }


def test_same_bar_entry_and_target_starts_with_entry():
    result = _evaluate([bar(0, low=100, high=110), bar(1, low=90)])
    assert (result.outcome, result.touched_at) == ("stopped", START)
    assert result.target_first_at is result.if_not_cancelled is None


@pytest.mark.parametrize(
    ("covered_until", "reason"),
    [(None, COVERAGE_UNPROVEN), (START + MINUTE, COVERAGE_GAP)],
)
def test_target_before_entry_requires_coverage_to_that_bar(covered_until, reason):
    result = _evaluate(
        [bar(0, low=102), bar(2, low=103, high=110)], covered_until=covered_until
    )
    assert (result.outcome, result.reason) == ("pending", reason)
    assert result.target_first_at is result.if_not_cancelled is None


def test_gap_after_proven_target_only_limits_the_counterfactual():
    result = _evaluate(
        [bar(0, low=101, high=110), bar(3)], covered_until=START + MINUTE
    )
    assert result.outcome == "target_before_touch"
    counterfactual = result.if_not_cancelled
    assert (counterfactual.outcome, counterfactual.reason) == ("pending", COVERAGE_GAP)
    assert counterfactual.touched_at is None


def test_non_buy_does_not_classify_target_before_touch():
    result = evaluate(
        LEVELS,
        [bar(0, low=101, high=110)],
        cutoff_at=START,
        evaluated_at=EXPIRY,
        covered_until=EXPIRY,
        buy_plan=False,
    )
    assert result.outcome == "not_touched"


def test_target_first_comparison_uses_the_cohort_and_separate_denominator():
    target_first = bar(0, low=101, high=110)
    samples = [
        [target_first, bar(1), bar(2, low=90)],
        [target_first, bar(1), bar(2, high=110)],
        [target_first],
        [bar(0), bar(1, high=110)],
    ]
    rows = [
        OutcomeRow(
            **_evaluate(bars).model_dump(),
            plan_id=index,
            market="kr",
            board="buy",
            rank=1 if index < 3 else 6,
            symbol="123456",
            valid_until=EXPIRY,
            cutoff_at=START,
            mock_only=True,
            scoring_run_id=None,
        )
        for index, bars in enumerate(samples)
    ]
    report = outcomes.cohort_report(
        outcomes.Cohort(rows, {1}), EXPIRY, limit=1, offset=3
    )
    target_group, touched_group = report.aggregate
    assert target_group.counts == {"target_before_touch": 3}
    assert target_group.touch_rate is target_group.target_first_rate is None
    assert touched_group.touch_rate == 1
    [comparison] = report.model_dump(mode="json")["target_first_comparison"]
    assert comparison == {
        "market": "kr",
        "board": "buy",
        "target_before_touch_count": 3,
        "later_touched_count": 2,
        "late_touch_outcomes": {"stopped": 1, "target_hit": 1},
        "mean_net_return": {"cost_10bp": "-0.001", "cost_25bp": "-0.0025"},
        "median_net_return": {"cost_10bp": "-0.001", "cost_25bp": "-0.0025"},
        "cancelled_net_return": "0",
    }
