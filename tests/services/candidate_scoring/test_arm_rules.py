"""hk 7590: arm rules (pure)."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction

import pytest

from app.services.candidate_scoring import arm_rules as r

T = datetime(2026, 11, 27, 1, 0, tzinfo=UTC)  # 10:00 KST
W = T - timedelta(hours=18)


def _row(**percentiles):
    return {
        "symbol": "005930",
        "factors": {name: {"percentile": value} for name, value in percentiles.items()},
    }


WEIGHTS = {name: {"weight": "1", "direction": 1} for name in r.CORE_PRICE_FACTORS}
CORE = dict.fromkeys(r.CORE_PRICE_FACTORS, "9/10")


def _input(**overrides):
    base = {
        "family": r.FAMILY_DISCLOSURE,
        "source": "dart",
        "source_id": "20261127000001",
        "symbol": "005930",
        "published_at": T - timedelta(hours=1),
        "first_received_at": T - timedelta(minutes=50),
        "revised_at": None,
        "relevance": "direct",
    }
    return r.NonPriceInput(**{**base, **overrides})


def test_rule_hash_is_stable_and_pins_the_numbers():
    assert len(r.RULE_SHA256) == 64
    assert r.rules()["price_score_min"] == "4/5"
    assert r.rules()["cost_bps"]["kr"] == "25"


def test_price_score_uses_only_price_factors_and_stored_weights():
    row = _row(**CORE, news_direction="0", traded_value_acceleration="1/2")
    weights = {**WEIGHTS, "traded_value_acceleration": {"weight": "2"}}
    score, reason = r.price_score(row, weights)
    assert reason is None
    # (5 * 9/10 + 2 * 1/2) / 7 ; news is not a price factor.
    assert score == Fraction(11, 2) / 7


def test_price_score_needs_every_core_factor():
    row = _row(**{**CORE, "rsi": None})
    assert r.price_score(row, WEIGHTS) == (None, "price_factor_missing:rsi")


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, r.INPUT_USABLE),
        ({"first_received_at": T + timedelta(seconds=1)}, r.INPUT_RECEIVED_LATE),
        ({"first_received_at": None}, r.INPUT_RECEIPT_UNKNOWN),
        (
            {"published_at": None, "first_received_at": T - timedelta(minutes=5)},
            r.INPUT_RELEASE_TIME_UNKNOWN,
        ),
        ({"revised_at": T + timedelta(hours=1)}, r.INPUT_REVISED),
        ({"revised_at": T - timedelta(minutes=1)}, r.INPUT_USABLE),
        ({"relevance": "pending"}, r.INPUT_RELEVANCE_UNKNOWN),
        (
            {"relevance": "confirmed", "relevance_judged_at": T + timedelta(minutes=1)},
            r.INPUT_RELEVANCE_UNKNOWN,
        ),
        (
            {"relevance": "confirmed", "relevance_judged_at": T - timedelta(minutes=1)},
            r.INPUT_USABLE,
        ),
        (
            {"relevance": "excluded", "relevance_judged_at": T - timedelta(minutes=1)},
            r.INPUT_NOT_RELEVANT,
        ),
        ({"published_at": T + timedelta(minutes=1)}, None),
        ({"published_at": W}, None),
        ({"published_at": None, "first_received_at": W - timedelta(minutes=1)}, None),
        (
            {
                "published_at": None,
                "first_received_at": None,
                "published_range": (W - timedelta(days=2), W - timedelta(days=1)),
            },
            None,
        ),
    ],
)
def test_classify_input(overrides, expected):
    assert r.classify_input(_input(**overrides), decision=T, window_start=W) == expected


def _summary(items, proven=()):
    return r.summarize_inputs(
        items, market="kr", decision=T, window_start=W, proven_families=proven
    )


def test_checked_none_found_needs_every_family_proven():
    # No rows at all. Disclosure proven, news unprovable: not collected.
    assert _summary([], proven={r.FAMILY_DISCLOSURE}).state == r.STATE_NOT_COLLECTED
    assert (
        _summary([], proven={r.FAMILY_DISCLOSURE, r.FAMILY_NEWS}).state
        == r.STATE_CHECKED_NONE
    )


def test_late_and_relevance_unknown_are_not_nothing_found():
    late = _input(first_received_at=T + timedelta(minutes=5))
    pending = _input(family=r.FAMILY_NEWS, relevance="pending")
    proven = {r.FAMILY_DISCLOSURE, r.FAMILY_NEWS}
    assert _summary([late], proven).state == r.STATE_LATE
    assert _summary([pending], proven).state == r.STATE_RELEVANCE_UNKNOWN
    summary = _summary([late, _input()], proven)
    assert summary.state == r.STATE_FOUND
    assert summary.counts == {r.INPUT_RECEIVED_LATE: 1, r.INPUT_USABLE: 1}
    [evidence] = [
        row for row in summary.as_dict()["inputs"] if row["state"] == r.INPUT_USABLE
    ]
    assert set(evidence) >= {
        "source_id",
        "published_at",
        "first_received_at",
        "revised_at",
    }


def test_coverage_proven_needs_a_recent_same_day_run():
    days = [date(2026, 11, 26), date(2026, 11, 27)]
    early = {"partition_date": days[0], "status": "succeeded", "finished_at": W}
    today = {
        "partition_date": days[1],
        "status": "succeeded",
        "finished_at": T - timedelta(minutes=10),
    }
    assert r.coverage_proven([early, today], days=days, decision=T)
    stale = {**today, "finished_at": T - timedelta(hours=2)}
    assert not r.coverage_proven([early, stale], days=days, decision=T)
    later = {**today, "finished_at": T + timedelta(minutes=1)}
    assert not r.coverage_proven([early, later], days=days, decision=T)
    failed = {**today, "status": "failed"}
    assert not r.coverage_proven([early, failed], days=days, decision=T)


def _decision(
    symbol,
    score,
    *,
    state=r.STATE_FOUND,
    eligibility=None,
    side="buy",
    market="kr",
    session="regular",
):
    return r.Decision(
        source=r.SOURCE_RUN,
        group="g",
        decision_key=f"k:{symbol}",
        market=market,
        session=session,
        side=side,
        symbol=symbol,
        decision_at=T,
        score=score,
        score_reason=None if score is not None else "price_factor_missing:rsi",
        eligibility_reason=eligibility,
        events=r.EventSummary(state, {}, {}),
    )


def test_select_arms_matches_c_to_b_count():
    group = [
        _decision("A1", Fraction(9, 10), state=r.STATE_NOT_COLLECTED),
        _decision("A2", Fraction(85, 100)),
        _decision("A3", Fraction(4, 5), state=r.STATE_LATE),
        _decision("A4", Fraction(1, 2)),
        _decision("A5", None),
        _decision("A6", Fraction(99, 100), eligibility="not_held", side="sell"),
    ]
    out = r.select_arms(group)
    assert [s for s in ("A1", "A2", "A3", "A4") if out[f"k:{s}"]["A"].entered] == [
        "A1",
        "A2",
        "A3",
    ]
    assert [s for s in ("A1", "A2", "A3") if out[f"k:{s}"]["B"].entered] == ["A2"]
    assert out["k:A1"]["B"].reason == "event_not_collected"
    assert out["k:A3"]["B"].reason == "event_late"
    # B entered once, so C takes the single best price score.
    assert [s for s in ("A1", "A2", "A3", "A4") if out[f"k:{s}"]["C"].entered] == ["A1"]
    assert out["k:A5"]["C"].reason == "price_factor_missing:rsi"
    assert {c.reason for c in out["k:A6"].values()} == {"not_held"}


def _quote(price, quantity=None, *, at=T):
    tier = r.QuoteTier(Decimal(price), quantity)
    return r.QuoteLookup(r.Quote((tier,), at, at, "test"))


def test_entry_outcomes_are_separate():
    buy = _decision("X", Fraction(9, 10))
    access = r.AccessFacts(cash=Decimal("5000000"))
    ok = r.enter(buy, access, _quote("70000", Decimal(200)))
    assert (ok.outcome, ok.quantity) == (r.OUT_FILLED, Decimal(14))
    assert (
        r.enter(
            _decision("X", Fraction(9, 10), session="post_regular"), access, None
        ).outcome
        == r.OUT_UNSUPPORTED_SESSION
    )
    assert (
        r.enter(buy, r.AccessFacts(cash=Decimal(0)), None).outcome == r.OUT_ZERO_FUNDS
    )
    assert (
        r.enter(buy, r.AccessFacts(cash=None, permission="refused"), None).outcome
        == r.OUT_PERMISSION_REFUSED
    )
    unknown = r.enter(buy, access, r.QuoteLookup(None, "quote_history_unavailable"))
    assert (unknown.outcome, unknown.reason) == (
        r.OUT_FILL_UNKNOWN,
        "quote_history_unavailable",
    )
    no_size = r.enter(buy, access, _quote("70000"))
    assert (no_size.outcome, no_size.reason) == (
        r.OUT_FILL_UNKNOWN,
        "quote_size_unknown",
    )
    short = r.enter(buy, access, _quote("70000", Decimal(13)))
    assert (short.outcome, short.reason) == (r.OUT_UNFILLED, "quote_size_short")
    whole = r.enter(buy, access, _quote("2000000", Decimal(1000)))
    assert (whole.outcome, whole.reason) == (r.OUT_UNFILLED, "notional_below_one_unit")
    # Unknown cash is not zero funds.
    assert (
        r.enter(buy, r.AccessFacts(cash=None), _quote("70000", Decimal("1e9"))).outcome
        == r.OUT_FILLED
    )


def test_net_pnl_pays_half_the_round_trip_per_fill():
    qty = Decimal(10)
    # buy 100, sell 110, kr 25bp round trip.
    pnl = r.net_pnl("kr", "buy", qty, Decimal(100), Decimal(110))
    assert pnl == Decimal(10) * Decimal(110) * (1 - Decimal("0.00125")) - Decimal(
        10
    ) * Decimal(100) * (1 + Decimal("0.00125"))
    # Selling a holding at 110 instead of holding to 100 avoided a fall.
    assert r.net_pnl("kr", "sell", qty, Decimal(110), Decimal(100)) > 0


def test_close_horizon_pending_and_exit_states():
    buy = _decision("X", Fraction(9, 10))
    entry = r.enter(buy, r.AccessFacts(cash=None), _quote("100", Decimal("1e9")))
    exit_at = T + timedelta(minutes=30)
    pending = r.close_horizon(
        buy, entry, "30m", exit_at=exit_at, exit_reason=None, lookup=None, as_of=exit_at
    )
    assert pending.outcome == r.H_PENDING
    later = exit_at + timedelta(hours=1)
    unknown = r.close_horizon(
        buy,
        entry,
        "30m",
        exit_at=exit_at,
        exit_reason=None,
        lookup=r.QuoteLookup(None, "no_quote"),
        as_of=later,
    )
    assert (unknown.outcome, unknown.reason) == (r.H_EXIT_FILL_UNKNOWN, "no_quote")
    short = r.close_horizon(
        buy,
        entry,
        "30m",
        exit_at=exit_at,
        exit_reason=None,
        lookup=_quote("105", Decimal(1)),
        as_of=later,
    )
    assert short.outcome == r.H_EXIT_UNFILLED
    crossed = r.close_horizon(
        buy,
        entry,
        "60m",
        exit_at=None,
        exit_reason=r.H_CROSSES_SESSION_END,
        lookup=None,
        as_of=later,
    )
    assert crossed.outcome == r.H_CROSSES_SESSION_END
    done = r.close_horizon(
        buy,
        entry,
        "30m",
        exit_at=exit_at,
        exit_reason=None,
        lookup=_quote("105", Decimal("1e9")),
        as_of=later,
    )
    assert done.outcome == r.H_MEASURED and done.net_pnl > 0


def test_max_drawdown():
    values = [Decimal(5), Decimal(-3), Decimal(-4), Decimal(10), Decimal(-1)]
    assert r.max_drawdown(values) == Decimal(7)
    assert r.max_drawdown([Decimal(-2)]) == Decimal(2)
    assert r.max_drawdown([]) == Decimal(0)


def test_summarize_reports_losses_avoided_and_gains_missed_against_a():
    def trade(symbol, arm, pnl):
        d = _decision(symbol, Fraction(9, 10))
        entry = r.Entry(
            r.OUT_FILLED,
            None,
            r.Quote((r.QuoteTier(Decimal(1), Decimal(1)),), T, T, "t"),
            Decimal(1),
            Decimal(1),
        )
        h = r.HorizonResult(
            "30m", r.H_MEASURED, None, T + timedelta(minutes=30), None, Decimal(pnl)
        )
        return r.Trade(d, arm, entry, h)

    trades = [
        trade("S1", "A", 100),
        trade("S2", "A", -40),
        trade("S3", "A", 30),
        trade("S1", "B", 100),
        trade("S3", "C", 30),
    ]
    groups = {g["arm"]: g for g in r.summarize(trades)}
    a, b, c = groups["A"], groups["B"], groups["C"]
    assert (a["sample_count"], a["net_pnl"], a["win_rate"]) == (3, "90", "0.6667")
    assert a["max_drawdown"] == "40"
    assert a["losses_avoided"] is None
    # B skipped S2 (-40) and S3 (+30).
    assert (b["losses_avoided"], b["gains_missed"]) == ("40", "30")
    # C skipped S1 (+100) and S2 (-40).
    assert (c["losses_avoided"], c["gains_missed"]) == ("40", "100")
    assert a["currency"] == "KRW"


def test_unmeasured_trades_count_but_carry_no_pnl():
    d = _decision("S1", Fraction(9, 10))
    entry = r.Entry(r.OUT_FILL_UNKNOWN, "no_quote")
    h = r.HorizonResult("30m", r.OUT_FILL_UNKNOWN, "no_quote", None)
    group = next(g for g in r.summarize([r.Trade(d, "A", entry, h)]) if g["arm"] == "A")
    assert group["attempts"] == 1
    assert group["entry_outcomes"] == {r.OUT_FILL_UNKNOWN: 1}
    assert (group["sample_count"], group["net_pnl"], group["win_rate"]) == (
        0,
        "0",
        None,
    )


def _filled(symbol, arm, pnl, *, filled_at, exit_at):
    d = _decision(symbol, Fraction(9, 10))
    quote = r.Quote((r.QuoteTier(Decimal(1), Decimal(1)),), filled_at, filled_at, "t")
    entry = r.Entry(r.OUT_FILLED, None, quote, Decimal(1), Decimal(1))
    h = r.HorizonResult("1d", r.H_MEASURED, None, exit_at, quote, Decimal(pnl))
    return r.Trade(d, arm, entry, h)


def test_b_and_c_rows_exist_when_they_take_no_trade():
    """hk 7590 review: zero-attempt arms still report what they skipped."""
    trades = [
        _filled("S1", "A", 50, filled_at=T, exit_at=T),
        _filled("S2", "A", -20, filled_at=T, exit_at=T),
    ]
    groups = {g["arm"]: g for g in r.summarize(trades)}
    assert set(groups) == {"A", "B", "C"}
    assert groups["B"]["attempts"] == 0 and groups["B"]["sample_count"] == 0
    assert (groups["B"]["losses_avoided"], groups["B"]["gains_missed"]) == ("20", "50")
    assert groups["C"]["a_trades_skipped_measured"] == 2


def test_drawdown_follows_the_actual_exit_fill_time():
    """Same scheduled exit; the loss filled first, so it starts the curve."""
    scheduled = T + timedelta(days=1)
    trades = [
        _filled(
            "A1",
            "A",
            100,
            filled_at=scheduled + timedelta(seconds=30),
            exit_at=scheduled,
        ),
        _filled(
            "Z9",
            "A",
            -60,
            filled_at=scheduled + timedelta(seconds=1),
            exit_at=scheduled,
        ),
        _filled(
            "M5",
            "A",
            -50,
            filled_at=scheduled + timedelta(seconds=40),
            exit_at=scheduled,
        ),
    ]
    [a] = [g for g in r.summarize(trades) if g["arm"] == "A"]
    # Fill order: -60, +100, -50 -> trough 60 from the zero peak.
    assert a["max_drawdown"] == "60"


def test_sell_is_sized_to_the_confirmed_holding():
    """One held share at 70,000 KRW never becomes a 14-share sale."""
    sell = _decision("X", Fraction(9, 10), side="sell")
    access = r.AccessFacts(cash=None, held_quantity=Decimal(1))
    entry = r.enter(sell, access, _quote("70000", Decimal(1000)))
    assert (entry.outcome, entry.quantity) == (r.OUT_FILLED, Decimal(1))
    big = r.enter(
        sell,
        r.AccessFacts(cash=None, held_quantity=Decimal(100)),
        _quote("70000", Decimal(1000)),
    )
    assert big.quantity == Decimal(14)
    unknown = r.enter(sell, r.AccessFacts(cash=None), _quote("70000", Decimal(1000)))
    assert (unknown.outcome, unknown.reason) == (
        r.OUT_UNFILLED,
        "holding_quantity_unknown",
    )


def test_exit_picks_the_first_tier_that_covers_the_open_quantity():
    """A narrow tier too small for the position falls through to a wider one."""
    buy = _decision("X", Fraction(9, 10))
    entry = r.enter(buy, r.AccessFacts(cash=None), _quote("100", Decimal("1e9")))
    quantity = entry.quantity
    tiers = (
        r.QuoteTier(Decimal("120"), quantity - 1),
        r.QuoteTier(Decimal("119"), quantity + 1),
    )
    exit_at = T + timedelta(minutes=30)
    done = r.close_horizon(
        buy,
        entry,
        "30m",
        exit_at=exit_at,
        exit_reason=None,
        lookup=r.QuoteLookup(r.Quote(tiers, exit_at, exit_at, "t")),
        as_of=exit_at + timedelta(hours=1),
    )
    assert (done.outcome, done.exit_price) == (r.H_MEASURED, Decimal("119"))


def test_every_in_window_input_is_serialized_with_its_state():
    late = _input(source_id="late-1", first_received_at=T + timedelta(minutes=5))
    rewritten = _input(
        source_id="dart-2", published_at=None, version_state=r.VERSION_REWRITTEN
    )
    summary = _summary([late, rewritten, _input(source_id="ok-3")])
    rows = {row["source_id"]: row for row in summary.as_dict()["inputs"]}
    assert rows["late-1"]["state"] == r.INPUT_RECEIVED_LATE
    assert rows["late-1"]["first_received_at"] == (T + timedelta(minutes=5)).isoformat()
    assert rows["dart-2"]["state"] == r.INPUT_REVISED
    assert rows["ok-3"]["state"] == r.INPUT_USABLE
    assert [item.source_id for item in summary.usable] == ["ok-3"]
