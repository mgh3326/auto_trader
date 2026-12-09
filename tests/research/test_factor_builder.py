from datetime import date, datetime, time, timedelta

import pytest

from research.factor_builder import (
    KST,
    Factor,
    Membership,
    MetricObservation,
    PointInTime,
    Strategy,
    Universe,
    backtest,
)

DAY = date(2026, 10, 1)
CUTOFF = datetime.combine(DAY, time(9), KST)
BEFORE = CUTOFF - timedelta(seconds=1)
AFTER = CUTOFF + timedelta(seconds=1)


def test_only_known_observation_versions_can_rank():
    inputs = PointInTime(
        [Membership(s, BEFORE) for s in ("A", "B", "C")] + [Membership("D", AFTER)],
        [
            MetricObservation("A", "per", DAY, BEFORE, 2),
            MetricObservation("A", "per", DAY, AFTER, 8),
            MetricObservation("B", "per", DAY, CUTOFF, 3),
            MetricObservation("C", "per", DAY + timedelta(days=1), BEFORE, 20),
            MetricObservation("D", "per", DAY, BEFORE, 100),
        ],
    )
    strategy = Strategy((Factor("per", "high"),))
    assert inputs.rank(strategy, CUTOFF) == ("B", "A")
    assert inputs.rank(strategy, AFTER) == ("D", "A", "B")


@pytest.mark.parametrize("flag", ["financial", "holding", "managed", "deficit"])
def test_universe_requires_known_sector_and_flag_clearance(flag):
    inputs = PointInTime(
        [
            Membership("A", BEFORE, sector="Tech", flags={flag: False}),
            Membership("B", BEFORE, sector="Tech", flags={flag: True}),
            Membership("C", BEFORE, sector="Tech"),
            Membership("D", BEFORE, sector="Other", flags={flag: False}),
            Membership(
                "E", BEFORE, delisted_on=DAY, sector="Tech", flags={flag: False}
            ),
            Membership("A", AFTER, sector="Other", flags={flag: False}),
        ],
        [MetricObservation(s, "per", DAY, BEFORE, 5) for s in "ABCDE"],
    )
    strategy = Strategy(
        (Factor("per", "high"),), Universe(frozenset({"Tech"}), frozenset({flag}))
    )
    assert inputs.rank(strategy, CUTOFF) == ("A",)
    assert inputs.rank(strategy, AFTER) == ()


def test_weighted_ranks_use_direction_and_exclude_missing_latest_values():
    inputs = PointInTime(
        [Membership(s, BEFORE) for s in "ABC"],
        [
            MetricObservation("A", "per", DAY, BEFORE, 1),
            MetricObservation("B", "per", DAY, BEFORE, 3),
            MetricObservation("C", "per", DAY - timedelta(days=1), BEFORE, 2),
            MetricObservation("C", "per", DAY, BEFORE, None),
            *(MetricObservation(s, "pbr", DAY, BEFORE, i) for i, s in enumerate("ABC")),
        ],
    )
    assert inputs.rank(
        Strategy((Factor("per", "low", 2), Factor("pbr", "high"))), CUTOFF
    ) == (
        "A",
        "B",
    )
    assert inputs.rank(
        Strategy((Factor("per", "low"), Factor("pbr", "high", 2))), CUTOFF
    ) == (
        "B",
        "A",
    )


def test_rebalance_marks_drift_then_restores_equal_weights():
    inputs = PointInTime(
        [Membership(s, BEFORE) for s in ("A", "B")],
        [MetricObservation(s, "per", DAY, BEFORE, 2) for s in ("A", "B")],
    )
    november = date(2026, 11, 2)
    closes = {
        DAY: {"A": 10, "B": 10},
        date(2026, 10, 2): {"A": 20, "B": 10},
        november: {"A": 20, "B": 10},
        date(2026, 11, 3): {"A": 20, "B": 20},
    }
    result = backtest(Strategy((Factor("per", "high"),)), inputs, closes)
    assert [day for day, _ in result.nav] == list(closes)
    assert [nav for _, nav in result.nav] == pytest.approx([1, 1.5, 1.5, 2.25])
    assert [event.day for event in result.rebalances] == [DAY, november]
    assert result.turnover == pytest.approx(1 + 1 / 3)
    quarterly = backtest(
        Strategy((Factor("per", "high"),), rebalance_months=3), inputs, closes
    )
    assert len(quarterly.rebalances) == 1
    assert quarterly.nav[-1][1] == pytest.approx(2)


def test_cost_charged_on_actual_buy_and_sell_not_daily_nav():
    november = date(2026, 11, 2)
    inputs = PointInTime(
        [Membership("A", BEFORE), Membership("B", BEFORE, listed_on=november)],
        [MetricObservation(s, "per", DAY, BEFORE, i) for i, s in enumerate("AB", 1)],
    )
    closes = {DAY: {"A": 10}, november: {"A": 10, "B": 10}}
    strategy = Strategy((Factor("per", "high"),), holding_count=1, cost_bps=100)
    result = backtest(strategy, inputs, closes)
    assert [event.holdings for event in result.rebalances] == [("A",), ("B",)]
    assert [nav for _, nav in result.nav] == pytest.approx([1 / 1.01, 0.99 / 1.01**2])
    for event, prev_nav in zip(result.rebalances, (1, result.nav[0][1]), strict=True):
        assert event.cost == pytest.approx(event.turnover * prev_nav * 0.01)


def test_selected_symbol_without_close_cannot_be_replaced_using_outcome_data():
    inputs = PointInTime(
        [Membership("A", BEFORE)], [MetricObservation("A", "per", DAY, BEFORE, 1)]
    )
    with pytest.raises(ValueError, match="Missing or invalid close"):
        backtest(Strategy((Factor("per", "high"),)), inputs, {DAY: {}})
