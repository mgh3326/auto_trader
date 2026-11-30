"""hk 7589: decision-time inputs, plan, and quote-only fills."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, time, timedelta
from decimal import Decimal

import pytest

from app.services.kr_session_replay.evaluator import (
    decision_inputs,
    evaluate,
    leg_cost,
    replay_plan,
)
from app.services.kr_session_replay.model import (
    KRX,
    NTX,
    BookLevel,
    DailyBar,
    DailyRevision,
    Quote,
    QuoteTape,
)
from app.services.kr_session_replay.segments import at_kst
from app.services.level_plans.rules import Plan
from tests.services.kr_session_replay.fixtures import (
    DAY,
    DECISION,
    bar,
    daily_history,
    minutes_000660,
)

pytestmark = pytest.mark.unit

D = Decimal
END = at_kst(DAY, time(20, 0))
NO_TAPE = QuoteTape(status="none", reason="no_stored_nxt_book")


def kst(clock: time) -> datetime:
    return at_kst(DAY, clock)


def plan(
    *,
    limit: int = 1_230_000,
    qty: int = 2,
    target: int = 1_250_000,
    stop: int = 1_220_000,
) -> Plan:
    return Plan(
        market="kr_nxt",
        symbol="000660",
        state="active",
        reason_code=None,
        rationale_codes=("test",),
        quote_currency="KRW",
        buy_limit_price=D(limit),
        buy_max_price=D(limit + 10_000),
        quantity=D(qty),
        notional=D(limit * qty),
        sell_target_price=D(target),
        stop_price=D(stop),
        invalidation_price=D(stop - 5_000),
        valid_until=END,
        budget=D(1_500_000),
        budget_source="default",
        data_cutoff=DECISION,
        last_bar_at=DECISION,
        mock_only=True,
        atr=D(10_000),
        support_price=D(1_225_000),
        resistance_price=D(1_250_000),
    )


def quote(clock: time, bids=(), asks=(), venue: str = NTX) -> Quote:
    return Quote(
        received_at=kst(clock),
        venue=venue,
        bids=tuple(BookLevel(D(p), D(q)) for p, q in bids),
        asks=tuple(BookLevel(D(p), D(q)) for p, q in asks),
    )


def tape(*quotes: Quote) -> QuoteTape:
    return QuoteTape(status="available", reason=None, quotes=quotes)


# ---- decision-time inputs -------------------------------------------------


def test_inputs_use_only_values_written_by_the_decision_time() -> None:
    history = daily_history()
    rewritten = replace(history[-1], ingested_at=DECISION + timedelta(hours=1))
    unknown = replace(history[-2], ingested_at=None)
    inputs = decision_inputs(
        [*history[:-2], unknown, rewritten], minutes_000660(), DAY, DECISION
    )
    # No logged revision proves the rewritten row's value at the decision.
    assert inputs.readiness["daily_bars_value_at_decision_unproven"] == 1
    assert inputs.readiness["daily_bars_write_time_unknown"] == 1
    assert inputs.readiness["daily_bars_used"] == len(history) - 2
    # Today's KRX regular bar is rebuilt from minutes and closes on the revision.
    today = inputs.bars[-1]
    assert today.close == D(1_240_000)
    assert today.open == D(1_221_000)
    assert inputs.readiness["auction_basis"] == "auction_revision"


def _rewritten_after(
    row: DailyBar, *, prev_written: datetime, close: Decimal
) -> DailyBar:
    later = DECISION + timedelta(hours=14)
    return replace(
        row,
        close=close,
        ingested_at=later,
        next_revision=DailyRevision(
            prev_open=row.open,
            prev_high=row.high,
            prev_low=row.low,
            prev_close=row.close,
            prev_volume=row.volume or D(0),
            prev_ingested_at=prev_written,
            observed_at=later,
        ),
    )


def test_settlement_confirmation_after_decision_keeps_every_bar() -> None:
    # hk 7589 review (high): a later same-value confirmation moved ingested_at on
    # every bar; the reviewed head dropped them all and the plan lost its history.
    history = daily_history()
    confirmed = [
        _rewritten_after(row, prev_written=row.ingested_at, close=row.close)
        for row in history
    ]
    inputs = decision_inputs(confirmed, minutes_000660(), DAY, DECISION)
    assert inputs.readiness["daily_bars_used"] == len(history)
    assert inputs.readiness["daily_bars_recovered_from_revision"] == len(history)
    built = replay_plan(
        "000660", inputs, decision_at=DECISION, expires_at=END, nxt_eligible=True
    )
    baseline = replay_plan(
        "000660",
        decision_inputs(history, minutes_000660(), DAY, DECISION),
        decision_at=DECISION,
        expires_at=END,
        nxt_eligible=True,
    )
    assert built.state == "active"
    assert built.buy_limit_price == baseline.buy_limit_price
    assert built.atr == baseline.atr


def test_value_changed_after_decision_is_replayed_as_it_stood() -> None:
    history = daily_history()
    last = history[-1]
    changed = _rewritten_after(last, prev_written=last.ingested_at, close=D(999_000))
    inputs = decision_inputs([*history[:-1], changed], minutes_000660(), DAY, DECISION)
    held = [bar for bar in inputs.bars if bar.time == last.time]
    assert held[0].close == last.close
    # A revision whose previous write was itself after the decision proves nothing.
    late = _rewritten_after(
        last, prev_written=DECISION + timedelta(minutes=1), close=D(999_000)
    )
    unproven = decision_inputs([*history[:-1], late], minutes_000660(), DAY, DECISION)
    assert unproven.readiness["daily_bars_value_at_decision_unproven"] == 1


def test_auction_revision_stored_after_decision_is_not_used() -> None:
    late = minutes_000660(revised_at=DECISION + timedelta(minutes=5))
    inputs = decision_inputs(daily_history(), late, DAY, DECISION)
    assert inputs.bars[-1].close == D(1_236_000)
    assert inputs.readiness["auction_basis"] == "unrevised_auction_bar"
    assert inputs.readiness["auction_revised_after_decision"] is True


def test_minute_rows_received_after_decision_are_dropped() -> None:
    rows = [
        replace(row, retrieved_at=DECISION + timedelta(minutes=1))
        if row.venue == KRX and row.start == kst(time(15, 30))
        else row
        for row in minutes_000660()
    ]
    inputs = decision_inputs(daily_history(), rows, DAY, DECISION)
    assert inputs.readiness["today_bar"] == "auction_close_not_known_at_decision"
    assert inputs.readiness["rows_received_after_decision"] == 1
    assert inputs.bars[-1].time.date() < DAY


def test_replay_plan_is_level_plan_v1_for_kr_nxt() -> None:
    inputs = decision_inputs(daily_history(), minutes_000660(), DAY, DECISION)
    built = replay_plan(
        "000660", inputs, decision_at=DECISION, expires_at=END, nxt_eligible=True
    )
    assert built.market == "kr_nxt"
    assert built.state == "active"
    assert built.valid_until == END
    assert built.buy_max_price == D(1_240_000)  # no chasing above today's close
    ineligible = replay_plan(
        "000660", inputs, decision_at=DECISION, expires_at=END, nxt_eligible=False
    )
    result = evaluate(ineligible, NO_TAPE, [], decision_at=DECISION, session_end=END)
    assert result["outcome"] == "unsupported_session"


# ---- fills ------------------------------------------------------------------


def test_without_a_stored_book_every_fill_is_unknown_even_when_bars_touch() -> None:
    result = evaluate(
        plan(limit=1_237_000, target=1_245_000, stop=1_200_000),
        NO_TAPE,
        minutes_000660(),
        decision_at=DECISION,
        session_end=END,
    )
    assert result["outcome"] == "unknown"
    assert result["entry"]["status"] == "unknown"
    assert result["entry"]["reason"] == "no_stored_nxt_book"
    assert result["entry"]["fill"] is None
    touch = result["entry"]["evidence"]
    assert touch["kind"] == "bar_touch_not_fill"
    assert touch["bar_start"] == "2026-11-30T16:31:00+09:00"
    target = result["exit"]["evidence"]["target"]
    assert target["bar_start"] == "2026-11-30T19:39:00+09:00"
    assert result["pnl"]["net"] is None


def test_buy_fills_on_the_next_ask_with_displayed_size_and_cost() -> None:
    quotes = tape(
        quote(time(16, 40), bids=[(1_230_000, 5)], asks=[(1_231_000, 5)]),
        quote(time(16, 41), bids=[(1_229_000, 5)], asks=[(1_230_000, 5)]),
        quote(
            time(19, 40), bids=[(1_250_000, 1), (1_249_000, 4)], asks=[(1_251_000, 3)]
        ),
    )
    result = evaluate(plan(qty=2), quotes, [], decision_at=DECISION, session_end=END)
    assert result["entry"]["status"] == "filled"
    assert result["entry"]["fill"]["at"] == "2026-11-30T16:41:00+09:00"
    assert result["entry"]["fill"]["price"] == "1230000"
    # Target 1,250,000: only the 1-share level is at or above the limit.
    assert result["exit"]["kind"] == "target"
    assert result["exit"]["status"] == "partial"
    assert result["outcome"] == "partial"
    assert result["pnl"]["net"] is None


def test_round_trip_pnl_after_cost() -> None:
    quotes = tape(
        quote(time(16, 41), bids=[(1_229_000, 5)], asks=[(1_230_000, 5)]),
        quote(time(19, 40), bids=[(1_250_000, 5)], asks=[(1_251_000, 3)]),
    )
    result = evaluate(plan(qty=2), quotes, [], decision_at=DECISION, session_end=END)
    assert result["outcome"] == "executable"
    pnl = result["pnl"]
    bought, sold = D(2_460_000), D(2_500_000)
    assert pnl["gross"] == "40000"
    assert pnl["buy_cost"] == format(leg_cost(bought, "buy"), "f") == "369"
    assert pnl["sell_cost"] == format(leg_cost(sold, "sell"), "f") == "5375"
    assert pnl["net"] == "34256"


def test_stop_sells_into_displayed_bids() -> None:
    quotes = tape(
        quote(time(16, 41), bids=[(1_229_000, 5)], asks=[(1_230_000, 5)]),
        quote(
            time(17, 0), bids=[(1_219_000, 1), (1_218_000, 3)], asks=[(1_221_000, 1)]
        ),
    )
    result = evaluate(plan(qty=2), quotes, [], decision_at=DECISION, session_end=END)
    assert result["exit"]["kind"] == "stop"
    assert result["exit"]["fill"]["price"] == "1218500"
    assert result["outcome"] == "executable"
    assert D(result["pnl"]["net"]) < 0


def test_expiry_uses_the_last_stored_bid_before_the_close() -> None:
    quotes = tape(
        quote(time(16, 41), bids=[(1_229_000, 5)], asks=[(1_230_000, 5)]),
        quote(time(19, 59), bids=[(1_233_000, 5)], asks=[(1_234_000, 5)]),
        quote(time(20, 0), bids=[(1_260_000, 5)], asks=[(1_261_000, 5)]),
    )
    result = evaluate(plan(qty=2), quotes, [], decision_at=DECISION, session_end=END)
    assert result["exit"]["kind"] == "expiry"
    assert result["exit"]["fill"]["price"] == "1233000"


def test_ask_above_limit_never_fills_even_if_a_bar_touched() -> None:
    quotes = tape(quote(time(16, 41), bids=[(1_230_000, 5)], asks=[(1_231_000, 5)]))
    touching = [bar(time(16, 41), NTX, 1_231_000, 1_232_000, 1_229_000, 1_231_000)]
    result = evaluate(plan(), quotes, touching, decision_at=DECISION, session_end=END)
    assert result["outcome"] == "unfilled"
    assert result["entry"]["evidence"]["bar_start"] == "2026-11-30T16:41:00+09:00"


def test_quotes_before_the_decision_or_from_krx_are_ignored() -> None:
    # hk 7589 review: no NXT quote inside the order window is no evidence at all.
    quotes = tape(
        quote(time(16, 20), bids=[(1_229_000, 5)], asks=[(1_230_000, 5)]),
        quote(time(16, 45), bids=[(1_229_000, 5)], asks=[(1_230_000, 5)], venue=KRX),
    )
    result = evaluate(plan(), quotes, [], decision_at=DECISION, session_end=END)
    assert result["outcome"] == "unknown"
    assert result["entry"]["reason"] == "no_nxt_quote_in_window"


def test_early_decision_only_uses_the_after_market_window() -> None:
    early = kst(time(15, 20))
    quotes = tape(
        quote(time(15, 45), bids=[(1_229_000, 5)], asks=[(1_230_000, 5)]),
        quote(time(16, 10), bids=[(1_228_000, 5)], asks=[(1_229_000, 5)]),
    )
    closing_window_bar = bar(
        time(15, 45), NTX, 1_230_000, 1_231_000, 1_229_000, 1_230_000
    )
    result = evaluate(
        plan(qty=1), quotes, [closing_window_bar], decision_at=early, session_end=END
    )
    assert result["would_be_order"]["valid_from"] == "2026-11-30T16:00:00+09:00"
    assert result["entry"]["fill"]["at"] == "2026-11-30T16:10:00+09:00"
    assert result["entry"]["evidence"]["bar_start"] is None


def test_zero_size_target_level_is_skipped_not_divided() -> None:
    quotes = tape(
        quote(time(16, 41), bids=[(1_229_000, 5)], asks=[(1_230_000, 5)]),
        quote(
            time(17, 0), bids=[(1_250_000, 0), (1_240_000, 5)], asks=[(1_251_000, 1)]
        ),
        quote(time(17, 5), bids=[(1_251_000, 5)], asks=[(1_252_000, 1)]),
    )
    result = evaluate(plan(qty=2), quotes, [], decision_at=DECISION, session_end=END)
    assert result["exit"]["kind"] == "target"
    assert result["exit"]["fill"]["at"] == "2026-11-30T17:05:00+09:00"


def test_open_session_takes_no_expiry_exit_and_claims_no_unfilled() -> None:
    quotes = tape(
        quote(time(16, 41), bids=[(1_229_000, 5)], asks=[(1_230_000, 5)]),
        quote(time(17, 0), bids=[(1_233_000, 5)], asks=[(1_234_000, 5)]),
    )
    at_1701 = kst(time(17, 1))
    result = evaluate(
        plan(qty=2),
        quotes,
        [],
        decision_at=DECISION,
        session_end=END,
        observed_until=at_1701,
    )
    assert result["exit"]["status"] == "unknown"
    assert result["exit"]["reason"] == "session_not_closed"
    assert result["outcome"] == "unknown"
    assert result["pnl"]["net"] is None
    never = tape(quote(time(16, 41), bids=[(1_240_000, 5)], asks=[(1_241_000, 5)]))
    pending = evaluate(
        plan(), never, [], decision_at=DECISION, session_end=END, observed_until=at_1701
    )
    assert pending["outcome"] == "unknown"
    assert pending["entry"]["reason"] == "session_not_closed"


def test_entry_size_short_is_partial_and_exit_without_bids_is_unknown() -> None:
    quotes = tape(quote(time(16, 41), bids=(), asks=[(1_230_000, 1), (1_231_000, 9)]))
    result = evaluate(plan(qty=2), quotes, [], decision_at=DECISION, session_end=END)
    assert result["entry"]["status"] == "partial"
    assert result["entry"]["fill"]["quantity"] == "1"
    assert result["exit"]["status"] == "unknown"
    assert result["outcome"] == "unknown"


def test_watch_plan_is_no_signal() -> None:
    watch = replace(plan(), state="watch", reason_code="zone_empty")
    result = evaluate(watch, NO_TAPE, [], decision_at=DECISION, session_end=END)
    assert result["outcome"] == "no_signal"
    assert result["would_be_order"] is None


def test_close_input_is_frozen_at_the_decision() -> None:
    from tests.services.kr_session_replay.fixtures import OFFICIAL_000660

    history = daily_history()
    minutes = minutes_000660()
    official = replace(
        OFFICIAL_000660,
        close=D(1_245_000),
        open=D(1_221_000),
        high=D(1_246_000),
        low=D(1_220_000),
    )
    before = decision_inputs(history, minutes, DAY, at_kst(DAY, time(15)), official)
    assert before.bars[-1].time.date() < DAY
    original = decision_inputs(history, minutes, DAY, DECISION)
    replayed = decision_inputs(history, minutes, DAY, DECISION, official)
    assert replayed == original
    assert replayed.readiness["close_basis"] == "auction_bar_provisional"
    assert replayed.bars[-1].close == D(1_240_000)
    after = decision_inputs(
        history,
        minutes,
        DAY,
        official.first_received_at + timedelta(seconds=1),
        official,
    )
    assert after.readiness["close_basis"] == "official_daily"
    assert after.bars[-1].close == D(1_245_000)


def test_auction_requires_closed_minute_and_original_receipt():
    auction = next(
        row
        for row in minutes_000660()
        if row.start == at_kst(DAY, time(15, 30)) and row.venue == KRX
    )
    receipt = at_kst(DAY, time(15, 31))
    auction = replace(auction, retrieved_at=receipt, revised_at=None)
    history = daily_history()
    assert (
        decision_inputs(history, [auction], DAY, receipt - timedelta(seconds=1))
        .bars[-1]
        .time.date()
        < DAY
    )
    assert (
        decision_inputs(history, [auction], DAY, receipt).bars[-1].close
        == auction.close
    )
    backfill = replace(auction, batch_id="minute-backfill-test")
    assert (
        decision_inputs(history, [backfill], DAY, DECISION).bars[-1].time.date() < DAY
    )
