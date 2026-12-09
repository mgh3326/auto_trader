from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from app.services.kr_screener.catalog import PRESETS
from app.services.kr_screener.fnguide import fnguide_metrics
from app.services.kr_screener.inputs import (
    _FNGUIDE,
    _OFFICIAL,
    _OFFICIAL_COMPLETENESS,
    _UNIVERSE,
    _UNIVERSE_CHANGED,
    _VALUATION,
    load_inputs,
)


def fact(section, item, slot, period, amount, qualifier=""):
    return {
        "section": section,
        "item_name": item,
        "column_key": slot,
        "column_label": period,
        "value_text": amount,
        "item_qualifier": qualifier,
    }


@pytest.fixture
def actuals():
    return [
        fact("finIncome", "(지배주주지분)당기순이익", "VAL3", "2025/12", "15"),
        fact(
            "finIncome", "(지배주주지분)당기순이익", "VAL4", "2026/09 (최근분기)", "25"
        ),
        fact(
            "finIncome", "(지배주주지분)당기순이익", "VAL5", "2025/09 (전년동기)", "10"
        ),
        fact("finBalance", "지배주주지분", "VAL4", "2026/09 (최근분기)", "150"),
        fact("finBalance", "부채총계", "VAL4", "2026/09 (최근분기)", "75"),
    ]


def test_contiguous_ttm_and_latest_parent_equity(actuals):
    metrics = fnguide_metrics(actuals, date(2026, 12, 8), Decimal("30000000000"))
    assert metrics["net_income_abs"] == 30
    assert metrics["per"] == 10
    assert metrics["pbr"] == 2
    assert metrics["roe"] == 20
    assert metrics["debt_ratio"] == 50


def test_ttm_rejects_wrong_comparative_periods_and_conflicts(actuals):
    cap = Decimal("30000000000")
    day = date(2026, 12, 8)
    for prior in ("2024/09 (전년동기)", "2025/06 (전년동기)", "2025/09(E)"):
        rows = [*actuals[:2], {**actuals[2], "column_label": prior}, *actuals[3:]]
        assert "roe" not in fnguide_metrics(rows, day, cap)
    conflicting = {**actuals[1], "value_text": "26"}
    assert "per" not in fnguide_metrics([*actuals, conflicting], day, cap)


@pytest.mark.asyncio
async def test_loader_selects_visible_fnguide_before_picking_snapshot_and_scales_naver(
    actuals,
):
    day = date(2026, 12, 8)
    cutoff = datetime(2026, 12, 9, tzinfo=UTC)
    known = datetime(2026, 12, 8, 17, tzinfo=UTC)

    class Result(list):
        def mappings(self):
            return self

        def scalar_one(self):
            return False

    rows = {
        _UNIVERSE: [{"symbol": "000001", "exchange": "KOSPI", "sector": None}],
        _OFFICIAL_COMPLETENESS: [{"market": "kospi"}, {"market": "kosdaq"}],
        _OFFICIAL: [
            {
                "symbol": "000001",
                "price": None,
                "market_cap": Decimal("30000000000"),
                "settled": True,
                "shares": None,
                "amount": None,
                "volume": None,
            }
        ],
        _VALUATION: [
            {
                "symbol": "000001",
                "per": Decimal(90),
                "pbr": None,
                "roe": Decimal(3),
                "dividend_yield": Decimal("0.0319"),
            }
        ],
        _FNGUIDE: [{"symbol": "000001", **fact} for fact in actuals],
    }

    class Reader:
        async def execute(self, statement, params):
            if statement == _FNGUIDE:
                query = str(statement)
                assert "observed_date <= :day" in query
                assert query.index(
                    "GREATEST(fetched_at, created_at) < :cutoff"
                ) < query.index("ORDER BY")
                assert params["cutoff"] == cutoff
                assert params["day"] == day
            if statement == _UNIVERSE_CHANGED:
                return Result()
            return Result({**row, "known_at": known} for row in rows.get(statement, ()))

    inputs = await load_inputs(Reader(), day, cutoff, (PRESETS["low_per_high_roe"],))
    assert inputs.universe["000001"]["per"] == 10
    assert inputs.universe["000001"]["roe"] == 20
    assert inputs.universe["000001"]["dividend_yield"] == Decimal("3.19")
    assert inputs.basis["fnguide_snapshots"] == known.isoformat()


def test_margins_require_period_alignment(actuals):
    rows = [
        *actuals,
        fact("finIncome", "매출액(수익)", "VAL3", "2025/12", "15"),
        fact("finIncome", "매출총이익", "VAL3", "2025/12", "10"),
        fact("finIncome", "매출총이익", "VAL4", "2026/09 (최근분기)", "25"),
        fact("finIncome", "매출총이익", "VAL5", "2025/09 (전년동기)", "10"),
    ]
    assert "gross_margin_ttm" not in fnguide_metrics(rows, date(2026, 12, 8), None)


def test_ttm_return_ratios_require_matching_balance_end(actuals):
    rows = [
        {**row, "column_label": "2025/12", "column_key": "VAL3"}
        if row["section"] == "finBalance"
        else row
        for row in actuals
    ]
    rows += [
        fact("finBalance", "자산총계", "VAL3", "2025/12", "180"),
    ]
    for item, annual, current, prior in (
        ("매출액(수익)", "105", "90", "80"),
        ("매출총이익", "60", "65", "55"),
    ):
        rows += [
            fact("finIncome", item, "VAL3", "2025/12", annual),
            fact("finIncome", item, "VAL4", "2026/09 (최근분기)", current),
            fact("finIncome", item, "VAL5", "2025/09 (전년동기)", prior),
        ]
    metrics = fnguide_metrics(rows, date(2026, 12, 8), Decimal("30000000000"))
    assert not {"roe", "roa", "gpa", "asset_turnover_ttm", "roic"} & metrics.keys()
    assert metrics["net_income_abs"] == 30 and "gross_margin_ttm" in metrics


def test_dart_asset_turnover_fallback_uses_percentage_points():
    from app.services.kr_screener.financials import financial_metrics

    metrics = financial_metrics(
        [
            {
                "period_end_date": date(2025, 12, 31),
                "period_type": "annual",
                "revenue": Decimal(100),
                "raw_payload": {
                    "income_statement": [
                        {
                            "sj_div": "BS",
                            "account_id": "ifrs-full_Assets",
                            "thstrm_amount": "100",
                        }
                    ]
                },
            }
        ],
        None,
    )
    assert metrics["asset_turnover"] == Decimal(100)


@pytest.mark.asyncio
async def test_one_unresolved_early_row_refuses_market_cap_ranking():
    day = date(2026, 12, 8)
    cutoff = datetime(2026, 12, 9, tzinfo=UTC)

    class Result(list):
        def mappings(self):
            return self

        def scalar_one(self):
            return False

    class Reader:
        async def execute(self, statement, params):
            rows = {
                _UNIVERSE: [
                    {"symbol": "000001", "exchange": "KOSPI", "sector": None},
                    {"symbol": "000002", "exchange": "KOSDAQ", "sector": None},
                ],
                _OFFICIAL_COMPLETENESS: [{"market": "kospi"}, {"market": "kosdaq"}],
                _OFFICIAL: [
                    {
                        "symbol": "000001",
                        "market_cap": Decimal(1000000),
                        "settled": True,
                        "price": None,
                        "amount": None,
                        "shares": None,
                    },
                    {
                        "symbol": "000002",
                        "market_cap": Decimal(2000000),
                        "settled": False,
                    },
                ],
            }
            return Result(dict(row, known_at=cutoff) for row in rows.get(statement, []))

    inputs = await load_inputs(Reader(), day, cutoff, (PRESETS["low_per_high_roe"],))
    assert inputs.unavailable_reason == "official_market_cap_unavailable"
    assert "market_cap" not in inputs.universe["000002"]
