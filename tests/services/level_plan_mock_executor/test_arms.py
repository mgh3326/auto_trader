from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.services.candidate_scoring.arm_rules import CORE_PRICE_FACTORS
from app.services.level_plan_mock_executor.ranking import price_only_ranks
from scripts import level_plan_arm_report as report

from .helpers import NOW, D

pytestmark = pytest.mark.unit


def test_price_ranks_use_stored_weights_intraday_move_and_ignore_nonprice():
    weights = {name: {"weight": "1"} for name in CORE_PRICE_FACTORS}
    weights.update(intraday_move={"weight": "0.5"}, news={"weight": "100"})

    def candidate(symbol, move, news, **fields):
        percentiles = dict.fromkeys(CORE_PRICE_FACTORS, "0.6")
        percentiles.update(intraday_move=move, news=news)
        return {
            "symbol": symbol,
            "rank": 1,
            "factors": {
                name: {"percentile": value} for name, value in percentiles.items()
            },
            **fields,
        }

    scores = {
        "rules": {"buy": weights},
        "buy": [
            candidate("ZZZ", "0.8", "0.1"),
            candidate("AAA", "0.2", "1"),
            candidate("AAA", "1", "1", row_kind="add_on"),
            candidate("BBB", "1", "1", rank=None),
            candidate("CCC", "0.8", "0.9"),
        ],
    }
    assert price_only_ranks(scores) == {"CCC": 1, "ZZZ": 2, "AAA": 3}


@pytest.mark.asyncio
async def test_binance_arms_are_not_applicable_without_journal_access(monkeypatch):
    def unexpected():
        pytest.fail("Binance applicability must not read the journal")

    monkeypatch.setattr(report, "MockStrategyRecorder", unexpected)
    result = await report.run(
        venue="binance_spot_demo", start=NOW, end=NOW + timedelta(days=1)
    )
    assert result["arm_status"] == "arms not applicable (no scoring run)"


def test_report_cli_counts_fills_and_compares_net_closed_results(monkeypatch, capsys):
    import json

    start, end = NOW, NOW + timedelta(days=1)

    def leg(arm, episode, kind, stamp, price, qty="1"):
        return SimpleNamespace(
            account_ref="paper",
            episode_id=episode,
            strategy_id=f"level_plan.v1.{arm}",
            opened_at=stamp if kind == "entry" else None,
            entry_price=D(price) if kind == "entry" else None,
            exit_price=D(price) if kind != "entry" else None,
            meta={
                "executor": "level_plan_mock",
                "arm": arm,
                "leg": kind,
                "net_qty": qty,
                "filled_qty": qty,
                "fill_observed_at": stamp.isoformat(),
            },
        )

    class Recorder:
        async def list_orders(self, *, venue):
            assert venue == "alpaca_paper"
            return [
                leg("full_score", "A", "entry", start - timedelta(days=1), "100", "2"),
                leg("full_score", "A", "target", start, "110"),
                leg("full_score", "A", "stop", start, "90"),
                leg("full_score", "B", "entry", start, "100"),
                leg("full_score", "B", "target", end, "110"),
                leg("price_only", "A", "entry", start, "100"),
                leg("price_only", "A", "target", start, "110"),
            ]

    monkeypatch.setattr(report, "MockStrategyRecorder", Recorder)
    assert (
        report.main(
            [
                "--venue",
                "alpaca_paper",
                "--from",
                start.isoformat(),
                "--to",
                end.isoformat(),
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["arms"]["full_score"] == {
        "entries": 1,
        "closed_round_trips": 1,
        "net_pnl": "-0.2000",
        "hit_rate": "0",
        "open_positions": 1,
    }
    assert result["arms"]["price_only"]["net_pnl"] == "9.8950"
    assert result["full_score_minus_price_only"]["net_pnl"] == "-10.0950"


def test_report_style_metrics_include_legacy_entries_as_passive():
    start, end = NOW, NOW + timedelta(days=1)

    def entry(episode, *, style=None, status="filled", price="101", stamp=start):
        filled = status == "filled"
        return SimpleNamespace(
            account_ref="paper",
            strategy_id="level_plan.v1",
            episode_id=episode,
            status=status,
            opened_at=stamp if filled else None,
            entry_price=D(price) if filled else None,
            exit_price=None,
            meta={
                "executor": "level_plan_mock",
                "leg": "entry",
                "plan": {"price_lower": "100"},
                "recorded_at": stamp.isoformat(),
                "filled_qty": "1" if filled else "0",
                "net_qty": "1" if filled else "0",
                **(
                    {"order_style": style, "entry_claimed_at": stamp.isoformat()}
                    if style
                    else {}
                ),
            },
        )

    legacy = entry("A", price="100")
    marketable = entry("B", style="marketable")
    exit_leg = SimpleNamespace(
        account_ref="paper",
        episode_id="B",
        strategy_id="level_plan.v1",
        exit_price=D("110"),
        meta={
            "executor": "level_plan_mock",
            "leg": "target",
            "filled_qty": "1",
            "fill_observed_at": start.isoformat(),
        },
    )
    result = report.summarize(
        [
            legacy,
            marketable,
            exit_leg,
            entry("C", style="marketable", status="accepted"),
            entry("D", style="marketable", status="planned"),
            entry("E", style="marketable", stamp=end),
        ],
        venue="alpaca_paper",
        start=start,
        end=end,
    )
    assert result["order_styles"] == {
        "passive": {
            "plans_with_entry_sent": 1,
            "broker_filled_entries": 1,
            "fill_rate": "1",
            "mean_entry_vs_plan_bps": "0",
            "closed_round_trips": 0,
            "net_pnl": "0",
        },
        "marketable": {
            "plans_with_entry_sent": 2,
            "broker_filled_entries": 1,
            "fill_rate": "0.5",
            "mean_entry_vs_plan_bps": "100.00",
            "closed_round_trips": 1,
            "net_pnl": "8.8945",
        },
    }
    assert "market|symbol|plan_version" in result["order_style_assignment"]


def test_kr_report_groups_entries_by_style_with_kr_costs():
    start, end = NOW, NOW + timedelta(days=1)

    def entry(episode, style, *, price, stamp=start):
        return SimpleNamespace(
            account_ref="mock",
            episode_id=episode,
            strategy_id="level_plan.level-plan-v2-rule-1",
            status="filled",
            opened_at=stamp,
            entry_price=D(price),
            exit_price=None,
            meta={
                "executor": "level_plan_mock",
                "leg": "entry",
                "order_style": style,
                "entry_claimed_at": stamp.isoformat(),
                "plan": {"symbol": "005930", "price_lower": "100"},
                "plan_version": 5,
                "filled_qty": "1",
                "net_qty": "1",
            },
        )

    marketable = entry("marketable", "marketable", price="101")
    passive = entry("passive", "passive", price="100")
    exit_leg = SimpleNamespace(
        account_ref="mock",
        episode_id="marketable",
        strategy_id="level_plan.level-plan-v2-rule-1",
        exit_price=D("110"),
        meta={
            "executor": "level_plan_mock",
            "leg": "target",
            "filled_qty": "1",
            "fill_observed_at": start.isoformat(),
        },
    )

    result = report.summarize(
        [marketable, passive, exit_leg],
        venue="kis_mock",
        start=start,
        end=end,
    )

    assert result["currency"] == "KRW"
    assert result["order_styles"]["marketable"]["plans_with_entry_sent"] == 1
    assert result["order_styles"]["marketable"]["broker_filled_entries"] == 1
    assert result["order_styles"]["marketable"]["closed_round_trips"] == 1
    assert result["order_styles"]["marketable"]["net_pnl"] == "8.73625"
    assert result["order_styles"]["passive"]["plans_with_entry_sent"] == 1
