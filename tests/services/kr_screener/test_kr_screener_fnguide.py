from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from app.services.kr_screener.catalog import PRESETS, Preset
from app.services.kr_screener.fnguide import fnguide_metrics
from app.services.kr_screener.inputs import (
    _FNGUIDE,
    _FNGUIDE_FINANCE,
    _FNGUIDE_ROE,
    _OFFICIAL,
    _OFFICIAL_COMPLETENESS,
    _UNIVERSE,
    _UNIVERSE_CHANGED,
    _VALUATION,
    load_inputs,
)
from tests.services.financial_data._pages import natural_rows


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
    metrics = fnguide_metrics(
        natural_rows(actuals), date(2026, 12, 8), Decimal("30000000000")
    )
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
        assert "roe" not in fnguide_metrics(natural_rows(rows), day, cap)
    # Same account name under another account code: the provider lists two lines.
    conflicting = {**actuals[1], "value_text": "26", "item_code": "299999"}
    assert "per" not in fnguide_metrics(natural_rows([*actuals, conflicting]), day, cap)


@pytest.mark.asyncio
@pytest.mark.parametrize("committed", [False, True])
async def test_loader_selects_visible_fnguide_before_picking_snapshot_and_scales_naver(
    actuals,
    committed,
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
        _FNGUIDE: [{"symbol": "000001", **fact} for fact in natural_rows(actuals)]
        if committed
        else [],
    }

    class Reader:
        async def execute(self, statement, params):
            if statement == _FNGUIDE:
                query = str(statement)
                # Eligibility is the confirming observation's, not the revision's.
                assert "o.observed_date <= :day" in query
                assert query.index(
                    "GREATEST(o.fetched_at, o.created_at, c.created_at) < :cutoff"
                ) < query.index("ORDER BY")
                assert "pg_xact_commit_timestamp(c.xmin)" in query
                assert "WHERE known_at < :cutoff" in query.split("ORDER BY", 1)[0]
                assert params["cutoff"] == cutoff
                assert params["day"] == day
            if statement == _UNIVERSE_CHANGED:
                return Result()
            return Result({**row, "known_at": known} for row in rows.get(statement, ()))

    inputs = await load_inputs(Reader(), day, cutoff, (PRESETS["low_per_high_roe"],))
    assert inputs.universe["000001"]["per"] == (10 if committed else 90)
    assert inputs.universe["000001"]["roe"] == (20 if committed else 3)
    assert inputs.universe["000001"]["dividend_yield"] == Decimal("3.19")
    assert inputs.basis.get("financial_statement_values:committed") == (
        known.isoformat() if committed else None
    )


def test_margins_require_period_alignment(actuals):
    rows = [
        *actuals,
        fact("finIncome", "매출액(수익)", "VAL3", "2025/12", "15"),
        fact("finIncome", "매출총이익", "VAL3", "2025/12", "10"),
        fact("finIncome", "매출총이익", "VAL4", "2026/09 (최근분기)", "25"),
        fact("finIncome", "매출총이익", "VAL5", "2025/09 (전년동기)", "10"),
    ]
    assert "gross_margin_ttm" not in fnguide_metrics(
        natural_rows(rows), date(2026, 12, 8), None
    )


def test_ttm_return_ratios_require_matching_balance_end(actuals):
    rows = [
        {**row, "column_label": "2025/12", "column_key": "VAL3"}
        if row["section"] == "finBalance"
        else row
        for row in actuals
    ]
    rows += [
        fact("finBalance", "자산총계", "VAL3", "2025/12", "180"),
        fact(
            "finCashFlow",
            "영업활동으로인한현금흐름",
            "VAL4",
            "2026/09 (최근분기)",
            "10",
        ),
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
    metrics = fnguide_metrics(
        natural_rows(rows), date(2026, 12, 8), Decimal("30000000000")
    )
    assert (
        not {"roe", "roa", "gpa", "asset_turnover_ttm", "roic", "accruals"}
        & metrics.keys()
    )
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
    fnguide = fnguide_metrics(
        natural_rows(
            [
                fact("finBalance", "자산총계", "VAL4", "2026/09 (최근분기)", "100"),
                fact(
                    "invValueIndex",
                    "매출액",
                    "VAL5",
                    "2026/09",
                    "25",
                    qualifier="GRP_CD=1",
                ),
            ]
        ),
        date(2026, 12, 8),
        None,
    )
    assert fnguide["asset_turnover"] == metrics["asset_turnover"]


@pytest.mark.asyncio
async def test_grade_v1_inputs_keep_original_roe_and_valuation_basis(
    actuals, monkeypatch
):
    from app.services.kr_screener import inputs as module

    day = date(2026, 12, 8)
    cutoff = datetime(2026, 12, 9, tzinfo=UTC)
    known = datetime(2026, 12, 8, 17, tzinfo=UTC)

    class Result(list):
        def mappings(self):
            return self

        def scalar_one(self):
            return False

    valuation = {
        "symbol": "000001",
        "per": Decimal(5),
        "pbr": Decimal(2),
        "roe": Decimal(10),
        "dividend_yield": Decimal("0.03"),
    }
    facts = [
        {"symbol": "000001", **row}
        for row in natural_rows(
            [*actuals, fact("invValueIndex", "EV/EBITDA", "VAL4", "2025/12", "7")]
        )
    ]
    rows = {
        _UNIVERSE: [{"symbol": "000001", "exchange": "KOSPI", "sector": None}],
        _VALUATION: [valuation],
        _FNGUIDE: facts,
    }

    class Reader:
        async def execute(self, statement, params):
            return Result(dict(row, known_at=known) for row in rows.get(statement, []))

    def compute(grade_inputs):
        grade = grade_inputs["000001"]
        assert grade["roe"] == Decimal(10)
        assert grade["dividend_yield"] == Decimal("0.03")
        assert "ev_ebitda" not in grade and "roic" not in grade
        return []

    monkeypatch.setattr(module, "compute_grades", compute)
    probe = Preset("roe_probe", (), sort_metric="roe")
    result = await load_inputs(Reader(), day, cutoff, (probe,), grades=True)
    assert result.universe["000001"]["roe"] == 20
    assert result.universe["000001"]["ev_ebitda"] == 7


def test_committed_read_requires_a_provable_commit_and_orders_by_observation_date():
    query = str(_FNGUIDE)
    # GREATEST ignores NULL, so the commit time is checked before it is combined.
    assert "WHEN o.source_committed_at IS NULL" not in query
    assert "IS NULL THEN NULL" in query
    # A backfilled confirmation is eligible only through its observation's commit time
    # and only for a fact whose legacy value rows shared that transaction.
    assert "WHEN o.backfilled THEN" in query
    assert "c.legacy_cell_proven IS TRUE" in query
    assert "THEN o.source_committed_at END" in query
    # A live confirmation is eligible through its own transaction; tracking off -> NULL.
    assert "current_setting('track_commit_timestamp') = 'on'" in query
    assert "pg_xact_commit_timestamp(c.xmin)" in query
    # Eligibility is filtered before the latest confirmation per fact is chosen, and the
    # choice follows the confirming observation's date, never the revision number.
    order_by = query[query.index("ORDER BY") :]
    assert "WHERE known_at < :cutoff" in query.split("ORDER BY", 1)[0]
    assert "revision_seq" not in order_by
    assert order_by.index("confirmed_date DESC") < order_by.index(
        "confirmation_id DESC"
    )
    assert (
        "ORDER BY source, symbol, category, account_code, account_name, account_group,"
        in query
    )
    # Every statement reader goes through the confirmations, not the revision rows.
    for statement in (_FNGUIDE, _FNGUIDE_ROE, _FNGUIDE_FINANCE):
        assert "financial_statement_confirmations" in str(statement)


def test_legacy_cells_are_timestamp_bound_before_per_fact_selection():
    for statement in (_FNGUIDE, _FNGUIDE_ROE, _FNGUIDE_FINANCE):
        query = str(statement)
        assert query.index("v.xmin = s.page_xid") < query.index("), legacy AS (")
        assert (
            "DISTINCT ON (symbol, category, account_name, item_code, account_group, item_qualifier, period_end, period_scope)"
            in query
        )
        assert "DISTINCT ON (s.symbol, s.page)" not in query


def test_opendart_resolves_canonical_filing_before_provider_fallback():
    query = str(_FNGUIDE)
    assert "ORDER BY direct DESC, filing DESC NULLS LAST, confirmed_date DESC" in query
    assert query.index("HAVING count(DISTINCT value) = 1") < query.index(
        "), candidates AS ("
    )


def test_trailing_financials_do_not_mix_reporting_bases():
    facts = natural_rows(
        [
            fact("finIncome", "영업이익", "VAL3", "2025/12", "100"),
            fact("finIncome", "영업이익", "VAL4", "2026/09 (최근분기)", "70"),
            fact("finIncome", "영업이익", "VAL5", "2025/09 (전년동기)", "40"),
        ]
    )
    annual, current, prior = facts
    rows = [
        {**annual, "basis": "OFS"},
        {**current, "basis": "CFS"},
        {**prior, "basis": "CFS"},
    ]
    day = date(2026, 12, 8)
    assert fnguide_metrics(rows, day, None)["op_income"] == Decimal(100)
    assert fnguide_metrics(
        [*rows, {**annual, "basis": "CFS", "value": Decimal(120)}], day, None
    )["op_income"] == Decimal(150)


def test_legacy_projection_retains_annual_dps_and_ignores_line_position():
    query = str(_FNGUIDE)
    assert "AND NOT (v.section = 'invDividend' AND v.column_key = 'VAL5')" not in query
    assert "[|](SEQ|GRP_CD)=[^|]*(?=[|])" in query
