"""Daily-capital calculations keep sessions paired and costs per trade."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, localcontext

from research.orb_replay.capital import (
    _bootstrap_mean_bounds,
    _required_sessions,
    daily_capital_metrics,
    plan_sample_size,
)
from research.orb_replay.rules import (
    ET,
    Bar,
    SymbolRuleResult,
    Trade,
    replay_symbol,
)


def _bars(
    day: date,
    *,
    signals: int,
    entry1: str = "100",
    entry2: str = "100",
    exit_: str = "101",
    missing: str | None = None,
) -> list[Bar]:
    bars: list[Bar] = []
    for minute in range(9 * 60 + 30, 10 * 60 + 1):
        label = f"{minute // 60:02d}:{minute % 60:02d}"
        if label == missing:
            continue
        close = "99"
        if 9 * 60 + 40 <= minute < 9 * 60 + 40 + signals:
            close = "101"
        open_ = "99"
        if label == "09:41":
            open_ = entry1
        elif label == "09:42":
            open_ = entry2
        elif label == "10:00":
            open_ = exit_
        bars.append(
            Bar(
                start=datetime(
                    day.year, day.month, day.day, minute // 60, minute % 60, tzinfo=ET
                ),
                open=Decimal(open_),
                high=Decimal("100")
                if minute < 9 * 60 + 35
                else max(Decimal(close), Decimal("100")),
                low=Decimal("98"),
                close=Decimal(close),
            )
        )
    return bars


def _results(
    symbol: str,
    sessions: list[date],
    *,
    incomplete: date | None = None,
    daily: dict[date, tuple[int, str, str, str]] | None = None,
):
    daily = daily or {}
    bars = {}
    for day in sessions:
        signals, entry1, entry2, exit_ = daily.get(day, (0, "100", "100", "100"))
        bars[day] = _bars(
            day,
            signals=signals,
            entry1=entry1,
            entry2=entry2,
            exit_=exit_,
            missing="09:50" if day == incomplete else None,
        )
    return replay_symbol(symbol, sessions, bars)


def test_daily_capital_pairing_costs_and_decomposition_sum() -> None:
    sessions = [date(2026, 6, 1), date(2026, 6, 2), date(2026, 6, 3), date(2026, 6, 4)]
    results = {
        "QQQ": _results(
            "QQQ",
            sessions,
            incomplete=sessions[3],
            daily={
                sessions[0]: (2, "100", "100", "101"),
                sessions[1]: (1, "100", "100", "100.1"),
            },
        ),
        "NVDA": _results(
            "NVDA",
            sessions,
            daily={sessions[0]: (2, "100", "100", "100.2")},
        ),
    }

    output = daily_capital_metrics(sessions=sessions, results=results, replicates=100)

    assert output["sample"]["common_complete_sessions"] == 3
    assert output["sample"]["excluded_by_symbol"]["QQQ"] == [
        {"session_date": sessions[3], "reason": "missing_bars"}
    ]
    by_cost = {row["cost_bp"]: row for row in output["costs"]}
    for _cost, row in by_cost.items():
        totals = row["decomposition_totals_bp"]
        assert totals["difference"] == (
            totals["both_trade_entry_delay"]
            + totals["n1_only_avoided_pnl"]
            + totals["n1_only_saved_cost"]
            + totals["no_trade"]
        )
        assert len(row["days"]) == 3
        assert row["days"][2]["n1_bp"] == Decimal(0)
        assert row["days"][2]["n2_bp"] == Decimal(0)
    assert by_cost[0]["days"][0]["n1_bp"] == Decimal(60)
    assert by_cost[10]["days"][0]["n1_bp"] == Decimal(50)
    assert by_cost[0]["days"][1]["difference_bp"] == Decimal(-5)
    assert by_cost[10]["days"][1]["difference_bp"] == Decimal(0)
    assert by_cost[10]["days"][1]["decomposition_bp"] == {
        "both_trade_entry_delay": Decimal(0),
        "n1_only_avoided_pnl": Decimal(-5),
        "n1_only_saved_cost": Decimal(5),
        "no_trade": Decimal(0),
    }


def test_long_decimal_gross_returns_preserve_exact_daily_decomposition() -> None:
    day = date(2026, 6, 1)

    def result(symbol: str, n: int, gross_bp: str | None) -> SymbolRuleResult:
        trades = (
            (
                Trade(
                    session_date=day,
                    signal_time="09:40",
                    entry_time="09:41",
                    entry_price=Decimal(1),
                    exit_time="10:00",
                    exit_price=Decimal(1),
                    gross_bp=Decimal(gross_bp),
                ),
            )
            if gross_bp is not None
            else ()
        )
        return SymbolRuleResult(
            symbol=symbol,
            n=n,
            sessions=1,
            scored_days=1,
            trade_days=len(trades),
            no_trade_days=int(not trades),
            incomplete_days=0,
            incomplete=(),
            trades=trades,
            costs=(),
        )

    results = {
        "QQQ": {
            1: result("QQQ", 1, "0.628506075157038124561834918"),
            2: result("QQQ", 2, "0.614318478338508743123609820"),
        },
        "NVDA": {
            1: result("NVDA", 1, "0.479285904672810803283011435"),
            2: result("NVDA", 2, None),
        },
    }

    output = daily_capital_metrics(sessions=[day], results=results, replicates=10)

    for cost in output["costs"]:
        row = cost["days"][0]
        pieces = row["decomposition_bp"]
        with localcontext() as context:
            context.prec = 60
            assert row["difference_bp"] == sum(
                (
                    pieces["both_trade_entry_delay"],
                    pieces["n1_only_avoided_pnl"],
                    pieces["n1_only_saved_cost"],
                    pieces["no_trade"],
                ),
                Decimal(0),
            )


def test_block_bootstrap_is_deterministic() -> None:
    values = [Decimal(value) for value in ("-2", "0", "3", "5", "-1", "4")]

    first = _bootstrap_mean_bounds(values, block_size=5, seed=7245, replicates=200)
    second = _bootstrap_mean_bounds(values, block_size=5, seed=7245, replicates=200)

    assert first == second
    assert first[0] <= first[1]


def test_sample_size_matches_the_preregistration_reference_table() -> None:
    assert [
        _required_sessions(
            Decimal(stddev), threshold=Decimal(2), detectable_mean=Decimal(5)
        )
        for stddev in ("20", "30", "40")
    ] == [349, 785, 1396]


def test_sample_size_planner_reports_counts_without_opening_a_forward_window() -> None:
    sessions = [date(2026, 6, day) for day in (1, 2, 3)]
    results = {
        "QQQ": _results(
            "QQQ",
            sessions,
            daily={sessions[1]: (1, "100", "100", "101")},
        ),
        "NVDA": _results("NVDA", sessions),
    }

    output = daily_capital_metrics(
        sessions=sessions, results=results, replicates=20, derive_sample_size=True
    )

    plan = output["sample_size_plan"]
    assert plan["method"] == "independent-day normal approximation"
    assert plan["chosen_sessions"] == max(
        plan["required_sessions_by_hypothesis"].values()
    )
    assert "confirmatory_start" not in plan
    assert "confirmatory_end" not in plan


def test_sample_size_planner_matches_independent_day_reference_values() -> None:
    plan = plan_sample_size(
        {"H1": Decimal(30), "H2": Decimal(20)},
        threshold=Decimal(2),
        detectable_mean=Decimal(5),
    )

    assert plan["required_sessions_by_hypothesis"] == {"H1": 785, "H2": 349}
    assert plan["chosen_sessions"] == 785


def test_sample_size_planner_reproduces_hk7245_detectable_plus_seven_estimate() -> None:
    plan = plan_sample_size(
        {"H1": Decimal("30.6933"), "H2": Decimal("14.7350")},
        threshold=Decimal(2),
        detectable_mean=Decimal(7),
    )

    assert plan["required_sessions_by_hypothesis"] == {"H1": 296, "H2": 69}
    assert plan["chosen_sessions"] == 296


def test_incomplete_on_either_symbol_excludes_common_date() -> None:
    day = date(2026, 6, 1)
    results = {
        "QQQ": _results("QQQ", [day]),
        "NVDA": _results("NVDA", [day], incomplete=day),
    }

    output = daily_capital_metrics(sessions=[day], results=results, replicates=10)

    assert output["sample"]["common_complete_sessions"] == 0
    assert output["sample"]["missing_common_fraction"] == Decimal(1)
    assert output["costs"][0]["bootstrap"]["H1"]["mean_bp_per_day"] is None
