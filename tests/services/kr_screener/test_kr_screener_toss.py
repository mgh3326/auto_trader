from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from app.services.kr_screener.catalog import METRICS, PRESETS, Filter, Preset
from app.services.kr_screener.evaluation import compare_full_set, evaluate
from app.services.kr_screener.inputs import _FLOW, _UNIVERSE, load_inputs
from app.services.kr_screener.technicals import technical_metrics


def test_toss_filter_boundaries_sort_and_full_set_reasons():
    preset = PRESETS["toss_12"]
    within_other_bounds = {"toss_pbr": Decimal(1), "week_high_age": Decimal(20)}
    universe = {
        "000001": {**within_other_bounds, "toss_per": Decimal(10)},
        "000002": {**within_other_bounds, "toss_per": Decimal(0)},
        "000003": {**within_other_bounds, "toss_per": Decimal("10.01")},
        "000004": within_other_bounds,
    }
    eval_ = evaluate(preset, universe)
    assert [row.symbol for row in eval_.ranked] == ["000002", "000001"]
    info = compare_full_set(eval_, ("000002", "000003", "000004", "000005"))
    assert info["precision"] == Decimal("0.5")
    assert info["recall"] == Decimal("0.25")
    assert info["jaccard"] == Decimal("0.2")
    assert [row["status"] for row in info["missed"]] == [
        "filtered_out",
        "not_computable",
        "not_computable",
    ]
    assert info["missed"][1]["missing"] == ("toss_per",)
    assert info["missed"][2]["reason"] == "outside_evaluation_universe"
    assert info["extra"][0]["symbol"] == "000001"
    assert (
        compare_full_set(evaluate(PRESETS["toss_4"], universe), ("000001",))["jaccard"]
        is None
    )


def test_full_set_distinguishes_proven_empty_and_no_data():
    preset = PRESETS["toss_12"]
    reference = ("000001",)
    rejected = compare_full_set(
        evaluate(preset, {"000001": {"toss_per": Decimal(-1)}}), reference
    )
    assert rejected["at_total"] == rejected["recall"] == rejected["jaccard"] == 0
    assert rejected["precision"] is None
    unknown = compare_full_set(evaluate(preset, {"000001": {}}), reference)
    assert unknown["at_total"] is unknown["recall"] is unknown["jaccard"] is None


def test_five_session_return_and_streak_require_the_full_window():
    dates = [date(2026, 12, 1) + timedelta(days=offset) for offset in range(6)]
    bars = [
        {
            "session_date": day,
            "close": Decimal(100 + index),
            "high": 110,
            "low": 95,
            "volume": 10,
        }
        for index, day in enumerate(dates)
    ]
    metrics = technical_metrics(bars, dates, {"ret_5d", "up_streak_days"})
    assert metrics["ret_5d"] == metrics["up_streak_days"] == 5
    del bars[3]
    metrics = technical_metrics(bars, dates, {"ret_5d", "up_streak_days"})
    assert "ret_5d" not in metrics
    assert "up_streak_days" not in metrics


def test_52_week_position_uses_closes_but_new_high_age_uses_highs():
    dates = [date(2025, 1, 1) + timedelta(days=offset) for offset in range(252)]
    bars = [
        {
            "session_date": day,
            "close": Decimal(100 + index),
            "high": 500 if index == 230 else 400,
            "low": 1,
            "volume": 10,
        }
        for index, day in enumerate(dates)
    ]
    result = technical_metrics(bars, dates, {"w52_pos", "week_high_age"})
    assert result["w52_pos"] == 100
    assert result["week_high_age"] == 21


@pytest.mark.asyncio
async def test_flow_amount_can_use_visible_lag_but_toss_delta_needs_both_sessions():
    day = date(2026, 12, 8)
    previous = date(2026, 12, 7)
    cutoff = datetime(2026, 12, 9, tzinfo=UTC)
    known = datetime(2026, 12, 8, tzinfo=UTC)

    class Result(list):
        def mappings(self):
            return self

        def scalar_one(self):
            return False

    class Reader:
        async def execute(self, statement, params):
            if statement == _UNIVERSE:
                return Result(
                    [
                        {
                            "symbol": "000001",
                            "exchange": "KOSPI",
                            "sector": None,
                            "known_at": known,
                        }
                    ]
                )
            if statement == _FLOW:
                assert params["day"] == day and params["previous_day"] == previous
                assert params["cutoff"] == cutoff
                query = str(statement)
                assert "symbol = ANY(:symbols)" in query.split("), latest AS", 1)[0]
                assert query.index(
                    "GREATEST(created_at, collected_at, updated_at) < :cutoff"
                ) < query.index("max(snapshot_date)")
                prior = {
                    "symbol": "000001",
                    "snapshot_date": previous,
                    "flow_day": previous,
                    "foreign_net": 7,
                    "institution_net": 6,
                    "individual_net": -13,
                    "close": Decimal(10),
                    "known_at": known,
                }
                return Result([prior])
            return Result()

    probe = Preset(
        "flow_probe",
        (Filter("frgn_net_delta", ">", Decimal(0)),),
        sort_metric="frgn_net",
    )
    inputs = await load_inputs(Reader(), day, cutoff, (probe,))
    assert inputs.universe["000001"]["frgn_net"] == 70
    assert inputs.universe["000001"]["frgn_net_vol"] == 7
    assert "frgn_net_delta" not in inputs.universe["000001"]


@pytest.mark.asyncio
@pytest.mark.parametrize("sessions_present", [19, 20])
async def test_turnover_requires_twenty_settled_candle_sessions(sessions_present):
    from app.services.kr_screener.inputs import _BARS, _OFFICIAL
    from app.services.market_events.session_calendar import trading_sessions_in_range

    day = date(2026, 12, 8)
    cutoff = datetime(2026, 12, 9, tzinfo=UTC)
    known = datetime(2026, 12, 8, 18, tzinfo=UTC)
    dates = trading_sessions_in_range("kr", day - timedelta(days=45), day)[
        -sessions_present:
    ]
    assert len(dates) == sessions_present

    class Result(list):
        def mappings(self):
            return self

        def scalar_one(self):
            return False

    class Reader:
        async def execute(self, statement, params):
            if statement == _UNIVERSE:
                return Result(
                    [
                        {
                            "symbol": "000001",
                            "exchange": "KOSPI",
                            "sector": None,
                            "known_at": known,
                        }
                    ]
                )
            if statement == _OFFICIAL:
                return Result(
                    [
                        {
                            "symbol": "000001",
                            "price": Decimal(100),
                            "market_cap": Decimal(1000000),
                            "amount": None,
                            "shares": None,
                            "known_at": known,
                        }
                    ]
                )
            if statement == _BARS:
                return Result(
                    {
                        "symbol": "000001",
                        "session_date": session,
                        "known_at": known,
                        "close": Decimal(100),
                        "high": Decimal(100),
                        "low": Decimal(100),
                        "volume": 100,
                    }
                    for session in dates
                )
            assert "FROM public.krx_official_daily" not in str(statement)
            return Result()

    preset = Preset(
        "turnover_probe", (Filter("ret_5d", ">=", Decimal(0)),), sort_metric="turnover"
    )
    inputs = await load_inputs(Reader(), day, cutoff, (preset,))
    assert inputs.universe["000001"]["ret_5d"] == 0
    assert inputs.universe["000001"].get("turnover") == (
        Decimal(1) if sessions_present == 20 else None
    )


def test_toss_provider_only_roe_unavailable_without_committed_versions():
    result = evaluate(PRESETS["toss_20"], {"000001": {"toss_per": Decimal(5)}})
    assert result.status == "not_computable"
    assert result.missing_metrics == ("roe_ttm",)
    assert METRICS["roe_ttm"].source == "no committed-publication evidence (hk 8641)"
