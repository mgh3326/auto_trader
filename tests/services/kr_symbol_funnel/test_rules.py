"""Stage rules of the KR symbol funnel (hk 8013): one closed reason each."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.services.kr_symbol_funnel import rules
from app.services.kr_symbol_funnel.vocabulary import (
    PLAN_WATCH_REASON,
    REASONS,
    SESSION_BY_NAME,
)

pytestmark = pytest.mark.unit

T0 = datetime(2026, 12, 1, 23, 0, tzinfo=UTC)  # 12-02 08:00 KST
PRE = SESSION_BY_NAME["nxt_pre"]
REG = SESSION_BY_NAME["regular"]
START = T0
END = T0 + timedelta(minutes=50)


def minutes(rows=3, receipt_lag=60, collector=40) -> rules.MinuteFacts:
    first_bar = T0
    return rules.MinuteFacts(
        rows=rows,
        first_bar=first_bar if rows else None,
        first_receipt=first_bar + timedelta(seconds=60 + receipt_lag) if rows else None,
        collector_symbols=collector,
    )


NO_ORIGIN = rules.OriginFacts(False, False, False, False)


def fact(**kw) -> rules.ScoringFact:
    base = {
        "run_id": "r1",
        "cutoff_at": T0 - timedelta(hours=1),
        "stored_at": T0 - timedelta(hours=1),
        "policy": "v5",
        "on_board": True,
    }
    return rules.ScoringFact(**{**base, **kw})


def plan(**kw) -> rules.PlanFact:
    base = {
        "plan_id": 7,
        "market": "kr_nxt",
        "state": "active",
        "reason_code": None,
        "buy_limit_price": Decimal("100000"),
        "valid_until": T0 + timedelta(days=3),
        "cutoff_at": T0 - timedelta(hours=2),
        "observed_at": T0 - timedelta(hours=2),
        "mock_only": True,
        "scoring_rank": 3,
    }
    return rules.PlanFact(**{**base, **kw})


# ------------------------------------------------------------- eligibility


def test_regular_session_needs_no_nxt_eligibility() -> None:
    assert rules.judge_nxt_eligibility(REG, None).state == "passed"


@pytest.mark.parametrize(
    ("facts", "state", "reason"),
    [
        (rules.EligibilityFacts(True, True), "passed", None),
        (rules.EligibilityFacts(True, False), "blocked", "not_targeted"),
        (rules.EligibilityFacts(True, None), "unknown", "unknown"),
        (rules.EligibilityFacts(False, None), "unknown", "unknown"),
        (None, "unknown", "unknown"),
    ],
)
def test_nxt_eligibility(facts, state, reason) -> None:
    row = rules.judge_nxt_eligibility(PRE, facts)
    assert (row.state, row.reason) == (state, reason)
    if state == "unknown":
        assert "kr_symbol_universe" in row.missing_source


# -------------------------------------------------------------- collection


def test_collection_passed_with_rows_and_origin() -> None:
    row = rules.judge_collection_target(
        PRE, minutes(), rules.OriginFacts(True, False, False, False)
    )
    assert row.state == "passed"
    assert row.known_at is not None
    assert row.detail["origins"] == ["pick_log"]


def test_collection_not_targeted_when_collector_ran_and_nothing_lists_it() -> None:
    row = rules.judge_collection_target(PRE, minutes(rows=0), NO_ORIGIN)
    assert (row.state, row.reason) == ("blocked", "not_targeted")


def test_collection_unknown_when_an_origin_lists_it_but_no_row() -> None:
    row = rules.judge_collection_target(
        PRE, minutes(rows=0), rules.OriginFacts(False, True, False, False)
    )
    assert row.state == "unknown"
    assert "targets_report" in row.missing_source


def test_collection_unknown_when_the_collector_stored_nothing_at_all() -> None:
    row = rules.judge_collection_target(PRE, minutes(rows=0, collector=0), NO_ORIGIN)
    assert row.state == "unknown"
    assert "no collector run is proven" in row.missing_source


# ------------------------------------------------------------ first minute


def test_first_minute_passed_within_the_receipt_lag() -> None:
    row = rules.judge_first_minute(PRE, minutes(receipt_lag=300))
    assert row.state == "passed"
    assert row.detail["first_quote_source"] == "not_read"


def test_first_minute_delayed_past_ten_minutes() -> None:
    row = rules.judge_first_minute(PRE, minutes(receipt_lag=601))
    assert (row.state, row.reason) == ("blocked", "delayed")
    assert row.detail["receipt_lag_seconds"] == 601


def test_first_minute_unknown_without_rows_and_records_the_quote() -> None:
    quote = T0 + timedelta(seconds=30)
    row = rules.judge_first_minute(
        PRE, minutes(rows=0), first_quote_at=quote, quote_source="book_tape"
    )
    assert row.state == "unknown"
    assert row.detail["first_quote_source"] == "book_tape"


# ----------------------------------------------------------------- scoring


DAY_START = T0 - timedelta(hours=9)  # 00:00 KST of the session day


def test_scoring_unknown_without_any_run() -> None:
    row = rules.judge_candidate_scoring([], DAY_START)
    assert row.state == "unknown"
    assert "failed attempts are not stored" in row.missing_source


def test_scoring_passed_when_ranked_in_a_run_of_the_day() -> None:
    ranked = fact(rank=4, cutoff_at=DAY_START + timedelta(hours=1))
    row = rules.judge_candidate_scoring([ranked], DAY_START)
    assert (row.state, row.detail["rank"]) == ("passed", 4)


def test_scoring_not_targeted_when_absent_from_the_latest_buy_board() -> None:
    row = rules.judge_candidate_scoring([fact(on_board=False)], DAY_START)
    assert (row.state, row.reason) == ("blocked", "not_targeted")


def test_scoring_policy_hold_when_excluded() -> None:
    row = rules.judge_candidate_scoring(
        [fact(unavailable="excluded", exclusion="market_risk")], DAY_START
    )
    assert (row.state, row.reason) == ("blocked", "policy_hold")


def test_scoring_delayed_when_pending_news_holds_readiness_down() -> None:
    row = rules.judge_candidate_scoring(
        [fact(unavailable="below_minimum_readiness", readiness=0.4, pending_news=2)],
        DAY_START,
    )
    assert (row.state, row.reason) == ("blocked", "delayed")
    assert row.detail["pending_news"] == 2


def test_scoring_unknown_names_the_missing_factor() -> None:
    row = rules.judge_candidate_scoring(
        [fact(unavailable="required_factor_missing:momentum", not_used=("momentum",))],
        DAY_START,
    )
    assert row.state == "unknown"
    assert "required_factor_missing:momentum" in row.missing_source


def test_scoring_older_run_rank_still_passes_when_latest_is_unranked_yesterday() -> (
    None
):
    old = fact(rank=2, cutoff_at=DAY_START - timedelta(hours=10))
    row = rules.judge_candidate_scoring([old], DAY_START)
    assert row.state == "passed"


# -------------------------------------------------------------- level plan


def test_plan_unknown_without_a_batch() -> None:
    row = rules.judge_level_plan(None, batch_in_force=False, scoring_rank=None)
    assert row.state == "unknown"
    assert "level_plan_batches" in row.missing_source


def test_plan_not_targeted_when_a_batch_exists_without_the_symbol() -> None:
    row = rules.judge_level_plan(None, batch_in_force=True, scoring_rank=25)
    assert (row.state, row.reason) == ("blocked", "not_targeted")
    assert row.detail["scoring_rank"] == 25


def test_plan_active_passes_and_carries_the_limit() -> None:
    row = rules.judge_level_plan(plan(), batch_in_force=True, scoring_rank=3)
    assert row.state == "passed"
    assert row.detail["buy_limit_price"] == "100000"


@pytest.mark.parametrize(("code", "reason"), sorted(PLAN_WATCH_REASON.items()))
def test_plan_watch_reasons_map_to_one_closed_reason(code, reason) -> None:
    row = rules.judge_level_plan(
        plan(state="watch", reason_code=code), batch_in_force=True, scoring_rank=1
    )
    assert row.reason == reason
    assert row.state == ("unknown" if reason == "unknown" else "blocked")
    assert row.reason in REASONS


def test_plan_watch_with_an_unmapped_code_is_unknown_with_the_code() -> None:
    row = rules.judge_level_plan(
        plan(state="watch", reason_code="brand_new_code"),
        batch_in_force=True,
        scoring_rank=1,
    )
    assert row.state == "unknown"
    assert "brand_new_code" in row.missing_source


# ------------------------------------------------------- trigger and order


def outcome(kind="pending", reason=None, touched=None) -> rules.OutcomeFact:
    return rules.OutcomeFact(kind, reason, touched)


def order(state="filled", at=START + timedelta(minutes=5)) -> rules.OrderFact:
    return rules.OrderFact("kiwoom_mock_order_ledger", "1", state, at)


def trigger(plan_=None, out=None, orders=()) -> rules.StageRow:
    return rules.judge_trigger_order(
        PRE, plan_ if plan_ is not None else plan(), out, orders, START, END
    )


def test_trigger_not_reached_without_an_active_plan() -> None:
    assert trigger(plan(state="watch", reason_code="zone_empty")).state == "not_reached"
    assert (
        rules.judge_trigger_order(PRE, None, None, (), START, END).state
        == "not_reached"
    )


def test_trigger_condition_not_met_when_covered_and_untouched() -> None:
    for kind in ("pending", "not_touched"):
        row = trigger(out=outcome(kind))
        assert (row.state, row.reason) == ("blocked", "condition_not_met")


def test_trigger_delayed_when_coverage_is_unproven() -> None:
    row = trigger(out=outcome("pending", "collection_coverage_unproven"))
    assert (row.state, row.reason) == ("blocked", "delayed")


def test_trigger_unknown_without_minutes() -> None:
    row = trigger(out=outcome("no_minute_bars"))
    assert row.state == "unknown"


def test_trigger_touch_without_any_order_is_not_a_fill() -> None:
    row = trigger(out=outcome("stopped", touched=START + timedelta(minutes=3)))
    assert row.state == "unknown"
    assert "a touch is not a fill" in row.missing_source
    assert row.detail["touch_label"] == "touch, not a fill"


def test_trigger_touch_in_another_session_is_unknown_not_a_miss() -> None:
    row = trigger(out=outcome("stopped", touched=START - timedelta(days=1)))
    assert row.state == "unknown"


@pytest.mark.parametrize(
    ("states", "state", "reason"),
    [
        (["filled"], "passed", None),
        (["open"], "blocked", "order_unfilled"),
        (["partial"], "blocked", "order_unfilled"),
        (["rejected"], "blocked", "order_unfilled"),
        (["cancelled"], "blocked", "order_unfilled"),
        (["refused"], "blocked", "policy_hold"),
        (["open", "filled"], "passed", None),
        (["unknown"], "unknown", "unknown"),
    ],
)
def test_trigger_order_states(states, state, reason) -> None:
    row = trigger(
        out=outcome("stopped", touched=START + timedelta(minutes=3)),
        orders=[order(s) for s in states],
    )
    assert (row.state, row.reason) == (state, reason)


def test_orders_outside_the_session_window_are_ignored() -> None:
    row = trigger(
        out=outcome("pending"), orders=[order("filled", at=END + timedelta(hours=1))]
    )
    assert row.reason == "condition_not_met"


# ----------------------------------------------------------------- verdict


def test_verdict_is_the_first_stage_that_did_not_pass() -> None:
    stages = [
        rules.passed("nxt_eligibility"),
        rules.blocked("collection_target", "not_targeted"),
        rules.unknown("first_minute", "x"),
    ]
    row = rules.verdict(stages)
    assert (row.state, row.reason) == ("blocked", "not_targeted")
    assert row.detail["blocking_stage"] == "collection_target"


def test_verdict_skips_not_reached_and_passes_when_everything_passed() -> None:
    row = rules.verdict([rules.passed("a"), rules.not_reached("b", "a")])
    assert (row.state, row.detail["blocking_stage"]) == ("passed", None)


def test_unknown_always_carries_a_missing_source() -> None:
    with pytest.raises(AssertionError):
        rules.StageRow("x", "unknown", "unknown")
    with pytest.raises(AssertionError):
        rules.StageRow("x", "blocked", "unknown")
