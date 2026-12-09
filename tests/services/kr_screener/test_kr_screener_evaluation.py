from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from app.services.kr_screener.catalog import METRICS, PRESETS
from app.services.kr_screener.evaluation import compare_top10, evaluate
from app.services.kr_screener.financials import financial_metrics, fnguide_annual_roe
from app.services.kr_screener.inputs import session_cutoff


def test_catalog_and_evaluation():
    assert len(METRICS) == 135
    assert METRICS["technical_rating"].status == "available"
    assert sum(p.family == "quantus" for p in PRESETS.values()) == 18
    assert sum(p.family == "toss_v1" for p in PRESETS.values()) == 11
    preset = PRESETS["low_per_high_roe"]
    rows = {
        "000001": {
            "per": Decimal("5"),
            "roe": Decimal("16"),
            "market_cap": Decimal("100"),
        },
        "000002": {
            "per": Decimal("10"),
            "roe": Decimal("16"),
            "market_cap": Decimal("100"),
        },
        "000003": {"per": Decimal("3"), "market_cap": Decimal("100")},
        "000004": {"per": Decimal("-1")},
    }
    result = evaluate(preset, rows)
    assert result.status == "computed"
    assert [(r.symbol, r.rank) for r in result.ranked] == [("000001", 1)]
    assert result.decisions["000002"].failed[0].value == Decimal("10")
    assert result.decisions["000003"].missing == ("roe",)
    assert result.decisions["000004"].status == "filtered_out"
    assert result.summary()["undeterminable"] == {"missing:roe": 1}
    assert result.summary()["undeterminable_symbols"] == 1
    assert set(result.summary()["caveats"]) == {"per", "roe"}

    unavailable = evaluate(PRESETS["toss_4"], rows)
    assert unavailable.status == "not_computable"
    assert unavailable.missing_metrics == ("revenue_cagr_3y_ttm", "income_cagr_3y_ttm")
    assert unavailable.undeterminable == {"unavailable_metric": 4}
    assert compare_top10(unavailable, ("000001",))["overlap_at_10"] is None


def test_comparison_distinguishes_filter_missing_rank_and_extras():
    preset = PRESETS["low_per_high_roe"]
    rows = {
        str(i).zfill(6): {
            "per": Decimal(i) / 2,
            "roe": Decimal("20"),
            "market_cap": Decimal(100 - i),
        }
        for i in range(1, 12)
    }
    rows["000012"] = {"per": Decimal("15")}
    rows["000013"] = {"per": Decimal("1"), "market_cap": Decimal("100")}
    result = compare_top10(
        evaluate(preset, rows), ("000001", "000011", "000012", "000013", "000014")
    )
    assert result["overlap_at_10"] == 1
    assert [row["status"] for row in result["missed"]] == [
        "ranked_below_10",
        "filtered_out",
        "not_computable",
        "not_computable",
    ]
    assert result["missed"][1]["failed"] == (
        {
            "metric": "per",
            "op": "<",
            "threshold": Decimal("10"),
            "value": Decimal("15"),
        },
    )
    assert result["missed"][2]["missing"] == ("roe",)
    assert result["missed"][3]["reason"] == "outside_evaluation_universe"
    assert result["extra"][0]["passed"][-1]["value"] == Decimal("20")


def test_cutoff_clamps_at_next_session_open_and_rejects_future_override():
    day = date(2026, 12, 4)  # Friday
    now = datetime(2026, 12, 8, tzinfo=UTC)
    assert session_cutoff(day, now) == datetime(2026, 12, 7, tzinfo=UTC)
    with pytest.raises(ValueError, match="no later than now"):
        session_cutoff(day, now, datetime(2026, 12, 9, tzinfo=UTC))
    with pytest.raises(ValueError, match="closed KR"):
        session_cutoff(date(2026, 12, 5), now)


def test_fnguide_annual_roe_uses_controlling_equity_and_rejects_conflicts():
    rows = [
        {"column_label": "2024/12", "item_name": "자본총계(지배)", "value_text": "100"},
        {"column_label": "2025/12", "item_name": "자본총계(지배)", "value_text": "120"},
        {
            "column_label": "2025/12",
            "item_name": "당기순이익(지배)",
            "value_text": "22",
        },
    ]
    assert fnguide_annual_roe([*rows, rows[-1]]) == Decimal("20")
    assert fnguide_annual_roe([*rows, {**rows[-1], "value_text": "23"}]) is None
    assert fnguide_annual_roe(rows[1:]) is None


def test_overlap_is_unknown_for_missing_ranking_and_zero_for_proven_empty_result():
    preset = PRESETS["low_per_high_roe"]
    candidate = {"per": Decimal(5), "roe": Decimal(20)}
    assert (
        compare_top10(evaluate(preset, {"000001": candidate}), ("000001",))[
            "overlap_at_10"
        ]
        is None
    )
    excluded = {**candidate, "per": Decimal(15)}
    assert (
        compare_top10(evaluate(preset, {"000001": excluded}), ("000001",))[
            "overlap_at_10"
        ]
        == 0
    )
    assert compare_top10(evaluate(preset, {}), ("000001",))["overlap_at_10"] is None


def test_latest_supported_eps_quarter_skips_annual_q4():
    def quarter(month, eps):
        return {
            "period_type": "quarterly",
            "period_end_date": date(2025, month, 28),
            "raw_payload": {
                "income_statement": [
                    {
                        "sj_div": "IS",
                        "account_id": "ifrs-full_BasicEarningsLossPerShare",
                        "thstrm_amount": str(eps),
                    }
                ]
            },
        }

    metrics = financial_metrics(
        [quarter(6, 100), quarter(9, 130), quarter(12, 450)], None
    )
    assert metrics["eps_growth_qoq"] == Decimal(30)
    assert "eps_growth_qoq" not in financial_metrics(
        [quarter(3, 80), quarter(9, 130), quarter(12, 450)], None
    )
