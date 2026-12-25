"""Provider response shapes, with no network or database."""

import itertools
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest

from app.services.financial_data.providers import (
    ProviderError,
    dart_page,
    fetch_dart_page,
    naver_page,
)

pytestmark = pytest.mark.unit

# Captured fields from the 005930 Naver mobile integration response.
NAVER_PAYLOAD = {
    "itemCode": "005930",
    "consensusInfo": {
        "itemCode": "005930",
        "createDate": "2026-12-10",
        "recommMean": "4.00",
        "priceTargetMean": "460,952",
    },
    "totalInfos": [
        {"code": "eps", "key": "EPS", "value": "31,809원"},
        {"code": "cnsEps", "key": "추정EPS", "value": "45,451원"},
    ],
}
# Shape from the official fnlttSinglAcntAll field table.
DART_PAYLOAD = {
    "status": "000",
    "list": [
        {
            "corp_code": "00126380",
            "rcept_no": "20260814000001",
            "bsns_year": "2026",
            "reprt_code": "11012",
            "sj_div": "IS",
            "account_id": "ifrs-full_Revenue",
            "account_nm": "매출액",
            "account_detail": "-",
            "thstrm_amount": "300",
            "thstrm_add_amount": "700",
            "frmtrm_q_amount": "100",
            "frmtrm_add_amount": "550",
            "currency": "KRW",
        },
        {
            "corp_code": "00126380",
            "rcept_no": "20260814000001",
            "bsns_year": "2026",
            "reprt_code": "11012",
            "sj_div": "BS",
            "account_id": "ifrs-full_Assets",
            "account_nm": "자산총계",
            "thstrm_amount": "5,000",
            "frmtrm_amount": "4,000",
            "currency": "KRW",
        },
    ],
}


def test_naver_keeps_estimate_distinct_from_actual_eps_and_provider_date():
    received = datetime(2026, 12, 11, 18, tzinfo=UTC)
    page = naver_page("005930", NAVER_PAYLOAD, received)
    assert page.fetched_at == received
    assert page.observed_date.isoformat() == "2026-12-12"
    by_metric = {row.metric: row for row in page.estimates}
    assert {metric: f.value for metric, f in by_metric.items()} == {
        "목표주가": Decimal(460952),
        "투자의견(점수)": Decimal("4.00"),
        "EPS": Decimal(45451),
    }
    assert by_metric["목표주가"].source_label == "평균 목표주가 (2026-12-10)"
    assert by_metric["EPS"].source_label == "추정EPS"
    assert {fact.lookback for fact in page.estimates} == {"current"}
    with pytest.raises(ProviderError, match="naver_symbol"):
        naver_page("000660", NAVER_PAYLOAD, received)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected"), [("013", ("CFS", "OFS")), ("020", ("CFS",))]
)
async def test_dart_uses_ytd_and_only_falls_back_after_explicit_no_data(
    status, expected
):
    divisions = []
    paced = []

    def respond(request):
        division = request.url.params["fs_div"]
        divisions.append(division)
        assert request.url.params["corp_code"] == "00126380"
        return httpx.Response(
            200, json={"status": status} if division == "CFS" else DART_PAYLOAD
        )

    async def pace():
        paced.append(True)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        if status == "020":
            with pytest.raises(ProviderError, match="dart_stop_020"):
                await fetch_dart_page(
                    client, "dummy", "005930", "00126380", 2026, "11012", pace
                )
        else:
            page = await fetch_dart_page(
                client, "dummy", "005930", "00126380", 2026, "11012", pace
            )
            assert page is not None
            assert page.page == "DART:2026:11012"
            assert "dummy" not in page.source_url
            assert {
                (f.category, f.period_label, f.period_scope, f.value)
                for f in page.statements
            } == {
                ("income", "2026/06", "interim", Decimal(700)),
                ("income", "2025/06", "interim", Decimal(550)),
                ("balance", "2026/06", "interim", Decimal(5000)),
                ("balance", "2025/12", "annual", Decimal(4000)),
            }
            assert all(f.qualifier.startswith("OFS|") for f in page.statements)
    assert tuple(divisions) == expected
    assert len(paced) == len(expected)


def test_direct_balance_and_interim_comparative_have_distinct_revision_keys():
    received = datetime(2026, 12, 12, tzinfo=UTC)
    balance = DART_PAYLOAD["list"][1]
    annual = dart_page(
        "005930",
        2025,
        "11011",
        "OFS",
        [
            {**balance, "rcept_no": "20260901000001", "thstrm_amount": "4500"},
        ],
        received,
    )
    interim = dart_page("005930", 2026, "11012", "OFS", [balance], received)
    direct = next(f for f in annual.statements if f.period_end.year == 2025)
    comparative = next(f for f in interim.statements if f.period_end.year == 2025)
    assert direct.period_end == comparative.period_end
    assert direct.key != comparative.key
    assert "|direct|" in direct.qualifier
    assert "|comparative/2026/11012|" in comparative.qualifier
    assert annual.source_url.endswith("rcpNo=20260901000001")


def test_dart_all_missing_amendment_preserves_original_fact_keys():
    received = datetime(2026, 12, 12, tzinfo=UTC)
    original_row = {
        **DART_PAYLOAD["list"][0],
        "frmtrm_amount": "200",
        "bfefrmtrm_amount": "100",
    }
    amended_row = {
        **original_row,
        "rcept_no": "20261212000001",
        "thstrm_amount": "-",
        "frmtrm_amount": "-",
        "bfefrmtrm_amount": "-",
    }
    original = dart_page("005930", 2025, "11011", "CFS", [original_row], received)
    amended = dart_page("005930", 2025, "11011", "CFS", [amended_row], received)
    assert len(amended.statements) == 3
    assert {f.key for f in amended.statements} == {f.key for f in original.statements}
    assert all(f.value is None and f.value_reason for f in amended.statements)


@pytest.mark.parametrize("missing_first", [True, False])
def test_dart_prefers_populated_duplicate_statement_row(missing_first):
    received = datetime(2026, 12, 12, tzinfo=UTC)
    populated = {
        **DART_PAYLOAD["list"][0],
        "ord": "2",
        "frmtrm_amount": "200",
        "bfefrmtrm_amount": "100",
    }
    missing = {
        **populated,
        "ord": "1",
        "thstrm_amount": "-",
        "frmtrm_amount": "-",
        "bfefrmtrm_amount": "-",
    }
    rows = [missing, populated] if missing_first else [populated, missing]
    page = dart_page("005930", 2025, "11011", "CFS", rows, received)
    assert {f.period_label: f.value for f in page.statements} == {
        "2025/12": Decimal(300),
        "2024/12": Decimal(200),
        "2023/12": Decimal(100),
    }
    assert len(page.statements) == 3
    with pytest.raises(ProviderError, match="dart_conflicting_account"):
        dart_page(
            "005930",
            2025,
            "11011",
            "CFS",
            [populated, {**populated, "thstrm_amount": "301"}],
            received,
        )


def test_budget_rotation_moves_the_entire_batch_on_later_runs():
    from datetime import timedelta

    from scripts.collect_financial_data import rotated_universe

    symbols = [f"{index:06d}" for index in range(2629)]
    now = datetime(2026, 12, 12, 16, tzinfo=UTC)
    batch = rotated_universe(symbols, now)
    assert sorted(batch) == symbols
    assert rotated_universe(symbols, now + timedelta(hours=1))[0] != batch[0]
    assert rotated_universe(symbols, now + timedelta(days=1))[0] != batch[0]


# --- hk 10448 C: a company-specific (-표준계정코드 미사용-) account with two amounts ---

UNSTANDARDIZED = "-표준계정코드 미사용-"


def _dart_line(code: str, name: str, thstrm: str, frmtrm: str = "-", bfe: str = "-"):
    return {
        **DART_PAYLOAD["list"][0],
        "account_id": code,
        "account_nm": name,
        "account_detail": "-",
        "thstrm_amount": thstrm,
        "frmtrm_amount": frmtrm,
        "bfefrmtrm_amount": bfe,
    }


def _annual(rows):
    return dart_page(
        "005930", 2025, "11011", "CFS", rows, datetime(2026, 12, 12, tzinfo=UTC)
    )


_REVENUE = [
    _dart_line("ifrs-full_Revenue", "매출액", "300", "200", "100"),
]
_LINE_10 = _dart_line(UNSTANDARDIZED, "계속영업손익", "10", "5", "1")
_LINE_11 = _dart_line(UNSTANDARDIZED, "계속영업손익", "11", "5", "1")
_LINE_MISSING = _dart_line(UNSTANDARDIZED, "계속영업손익", "-", "-", "-")


@pytest.mark.parametrize(
    "extra",
    [
        [_LINE_10, _LINE_11],
        [_LINE_11, _LINE_10],
        [_LINE_10, _LINE_10, _LINE_11],
        [_LINE_11, _LINE_11, _LINE_10],
        [_LINE_10, _LINE_11, _LINE_MISSING],
        [_LINE_MISSING, _LINE_10, _LINE_11, _LINE_11],
        [_LINE_11, _LINE_MISSING, _LINE_10],
    ],
    ids=[
        "10-11",
        "11-10",
        "10-10-11",
        "11-11-10",
        "then-all-missing",
        "missing-first-repeated",
        "missing-between",
    ],
)
def test_a_placeholder_key_with_two_amounts_is_left_out_in_any_order(extra):
    page = _annual(_REVENUE + extra)
    labels = {(f.account_name, f.period_label): f.value for f in page.statements}
    # The conflicting key is absent: neither amount, and no all-missing value re-adds it.
    assert ("계속영업손익", "2025/12") not in labels
    # The filing's other facts are stored, including the same line's other periods.
    assert labels[("매출액", "2025/12")] == Decimal(300)
    assert labels[("매출액", "2024/12")] == Decimal(200)
    assert labels[("계속영업손익", "2024/12")] == Decimal(5)
    assert page.conflicting_facts == 1


def test_identical_placeholder_rows_collapse_and_count_nothing():
    page = _annual(
        _REVENUE
        + [_LINE_10, _dart_line(UNSTANDARDIZED, "계속영업손익", "10", "5", "1")]
    )
    assert ("계속영업손익", "2025/12") in {
        (f.account_name, f.period_label) for f in page.statements
    }
    assert page.conflicting_facts == 0


@pytest.mark.parametrize(
    "rows",
    [
        [_REVENUE[0], _dart_line("ifrs-full_Revenue", "매출액", "301")],
        [_dart_line("ifrs-full_Revenue", "매출액", "301"), _REVENUE[0]],
        [_LINE_10, _dart_line("ifrs-full_Revenue", "매출액", "301"), _REVENUE[0]],
    ],
    ids=["standard-first", "standard-second", "placeholder-before"],
)
def test_a_standard_account_with_two_amounts_still_rejects_the_filing(rows):
    with pytest.raises(ProviderError, match="dart_conflicting_account"):
        _annual(rows)


def _thstrm_rows(*thstrm_values: str, code: str = UNSTANDARDIZED):
    """Rows of one line that differ only in the 2025 amount."""
    return [
        _dart_line(code, "계속영업손익", value, "5", "1") for value in thstrm_values
    ]


@pytest.mark.parametrize(
    "order", list(itertools.permutations(range(3))), ids=lambda o: "".join(map(str, o))
)
@pytest.mark.parametrize(
    "values",
    [("-", "10", "abc"), ("abc", "-", "10"), ("abc", "-", "-")],
    ids=[
        "missing-populated-unparsable",
        "unparsable-missing-populated",
        "two-absent-reasons",
    ],
)
def test_a_placeholder_populated_amount_survives_any_order_of_absent_rows(
    order, values
):
    """hk 10448 review: absent amounts never conflict with each other or with a value, so
    the populated amount is kept (and the key is not left out) in every row order."""
    rows = [_thstrm_rows(*values)[index] for index in order]
    page = _annual(_REVENUE + rows)
    labels = {(f.account_name, f.period_label): f.value for f in page.statements}
    expected = Decimal(10) if "10" in values else None
    assert labels.get(("계속영업손익", "2025/12")) == expected
    assert labels[("계속영업손익", "2024/12")] == Decimal(5)
    assert page.conflicting_facts == 0


@pytest.mark.parametrize(
    "order", list(itertools.permutations(range(3))), ids=lambda o: "".join(map(str, o))
)
@pytest.mark.parametrize(
    "values",
    [("-", "10", "11"), ("10", "11", "-")],
    ids=["absent-then-two-amounts", "two-amounts-then-absent"],
)
def test_a_placeholder_key_with_two_amounts_is_left_out_with_an_absent_row(
    order, values
):
    rows = [_thstrm_rows(*values)[index] for index in order]
    page = _annual(_REVENUE + rows)
    assert ("계속영업손익", "2025/12") not in {
        (f.account_name, f.period_label) for f in page.statements
    }
    assert page.conflicting_facts == 1


@pytest.mark.parametrize(
    "values",
    [("-", "10"), ("10", "-"), ("abc", "10"), ("-", "abc")],
    ids=[
        "missing-first",
        "populated-first",
        "unparsable-populated",
        "missing-unparsable",
    ],
)
def test_a_standard_code_with_an_absent_and_a_populated_amount_still_rejects(values):
    """A standard account code keeps the rule it always had: any differing state rejects."""
    with pytest.raises(ProviderError, match="dart_conflicting_account"):
        _annual(_thstrm_rows(*values, code="ifrs-full_Revenue") + _REVENUE)
