"""hk 6508: pure parser over saved FnGuide HTML (no network)."""

from __future__ import annotations

import pytest

from app.services.fnguide_consensus.parser import (
    PageRejected,
    classify_page,
    parse_charts,
    parse_page,
    to_exact_decimal,
)
from tests.services.fnguide_consensus._helpers import (
    FETCHED,
    OBSERVED,
    load_fixture,
    parse_fixture,
)

pytestmark = pytest.mark.unit


def _values(parsed, section, item, qualifier=""):
    return {
        v.column_key: v
        for v in parsed.values
        if v.section == section
        and v.item_name == item
        and v.item_qualifier == qualifier
    }


def test_724900_target_price_and_opinion_rows_are_exact_decimal_strings() -> None:
    parsed = parse_fixture("724900_consensus.html", symbol="724900")

    assert parsed.status == "parsed"
    assert parsed.reason is None
    assert parsed.company_name == "테스트종목A"

    target = _values(parsed, "consensus", "목표주가")
    assert {k: v.value_text for k, v in target.items()} == {
        "VAL1": "12345.67",
        "VAL2": "12000.00",
        "VAL3": "11800.50",
        "VAL4": "11000.00",
        "VAL5": "9800.25",
    }
    assert {v.unit for v in target.values()} == {"(원)"}
    assert {v.digit for v in target.values()} == {0}
    assert all(v.value_reason is None for v in target.values())

    opinion = _values(parsed, "consensus", "투자의견(점수)")
    assert opinion["VAL1"].value_text == "3.75"
    assert opinion["VAL3"].value_text == "3.80"
    assert {v.digit for v in opinion.values()} == {2}
    assert opinion["VAL1"].unit is None


def test_header_labels_are_kept_as_the_page_gives_them() -> None:
    parsed = parse_fixture("724900_consensus.html", symbol="724900")

    target = _values(parsed, "consensus", "목표주가")
    assert target["VAL2"].column_label == "1개월전"
    assert target["VAL5"].column_label == "1년전"
    # The page's own header text for VAL1 is kept verbatim, not reinterpreted.
    assert target["VAL1"].column_label == "당기순이익"


def test_724902_has_a_reason_and_no_fabricated_consensus_rows() -> None:
    parsed = parse_fixture("724902_consensus.html", symbol="724902")

    assert parsed.reason == "all_consensus_values_null"
    assert not any(v.section == "consensus" for v in parsed.values)
    assert all(v.item_name != "목표주가" for v in parsed.values)
    # The chart values that do exist are not read by anything, so none is stored.
    assert parsed.value_count == 0
    assert parsed.skipped_items > 0


def test_reports_are_deduplicated_with_date_and_broker() -> None:
    parsed = parse_fixture("724900_consensus.html", symbol="724900")

    first = parsed.reports[0]
    assert first.broker == "가상증권"
    assert first.analyst == "홍길동"
    assert first.title == "테스트종목 전망 점검"
    assert first.report_date is not None
    assert first.report_date.isoformat() == "2026-11-24"
    assert first.source_report_id == "700001"
    assert len({r.report_hash for r in parsed.reports}) == len(parsed.reports)


def test_invest_chart_rows_keep_qualifiers_and_strip_thousands_separators() -> None:
    parsed = parse_fixture("724900_invest.html", symbol="724900", page="Invest")

    eps = _values(parsed, "invValueIndex", "EPS", "GRP_CD=3")
    assert eps["VAL1"].item_qualifier == "GRP_CD=3"
    assert eps["VAL1"].value_text == "1234"
    assert eps["VAL1"].column_label == "2024/12"
    assert eps["VAL1"].unit == "(원)"

    dps = _values(parsed, "invDividend", "DPS")
    assert dps["VAL1"].value_text == "1250"
    assert dps["VAL1"].column_label == "2024/12"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1,234.50", ("1234.50", None)),
        ("12345.67", ("12345.67", None)),
        ("-37.5", ("-37.5", None)),
        (None, (None, "missing")),
        ("", (None, "missing")),
        ("-", (None, "missing")),
        ("abc", (None, "unparsable")),
        ("1e5", (None, "unparsable")),
        ("12%", (None, "unparsable")),
        (True, (None, "unparsable")),
        (12.5, (None, "unparsable")),
        ("１２３", (None, "unparsable")),
        ("٣٤", (None, "unparsable")),
    ],
)
def test_to_exact_decimal(raw, expected) -> None:
    assert to_exact_decimal(raw) == expected


def test_page_for_another_company_is_rejected() -> None:
    with pytest.raises(PageRejected) as excinfo:
        parse_page(
            load_fixture("724900_consensus.html"),
            symbol="724901",
            page="Consensus",
            observed_date=OBSERVED,
            fetched_at=FETCHED,
            source_url="https://wcomp.fnguide.com/x",
        )
    assert excinfo.value.kind == "code_mismatch"


def test_login_page_is_rejected_not_parsed() -> None:
    html = "<html><head><title>로그인 | FnGuide</title></head><body></body></html>"
    assert classify_page(html, "724900") == ("로그인 | FnGuide", "login_or_missing")


def test_header_and_data_must_be_adjacent_members_of_one_object() -> None:
    separated = 'x: {"header":[{"ID":"VAL1","NM":"a"}], "other": 1, "data":[{"NAME":"n","VAL1":"1"}]}'
    charts, unparsed = parse_charts(separated)
    assert "x" not in charts
    assert unparsed == 0

    adjacent = 'x: {"header":[{"ID":"VAL1","NM":"a"}],"data":[{"NAME":"n","VAL1":"1"}]}'
    charts, _ = parse_charts(adjacent)
    assert charts["x"].data == [{"NAME": "n", "VAL1": "1"}]

    reversed_order = 'y: {"data":[{"NAME":"m","VAL1":"2"}],"header":[{"CD":"VAL1","YYMM":"2020/12"}]}'
    charts, _ = parse_charts(reversed_order)
    assert charts["y"].header == [{"CD": "VAL1", "YYMM": "2020/12"}]


def test_string_values_with_brackets_do_not_break_matching() -> None:
    html = (
        'z: {"header":[{"ID":"VAL1","NM":"a]b"}],"data":[{"NAME":"x[y]","VAL1":"5"}]}'
    )
    charts, unparsed = parse_charts(html)
    assert unparsed == 0
    assert charts["z"].data == [{"NAME": "x[y]", "VAL1": "5"}]


def test_no_provider_payload_is_kept_on_the_parsed_page() -> None:
    for name, page in (
        ("724900_consensus.html", "Consensus"),
        ("724900_invest.html", "Invest"),
    ):
        parsed = parse_fixture(name, symbol="724900", page=page)
        assert not hasattr(parsed, "raw_embedded")
        assert not hasattr(parsed, "headers")


def test_page_with_cells_in_no_mapped_section_is_no_values_with_a_reason() -> None:
    html = (
        "<html><head><title>테스트(724900) | Invest</title></head><body>"
        '<script>w: {"header":[{"ID":"VAL1","NM":"a"}],'
        '"data":[{"NAME":"n","VAL1":"1"}]}</script></body></html>'
    )
    parsed = parse_page(
        html,
        symbol="724900",
        page="Invest",
        observed_date=OBSERVED,
        fetched_at=FETCHED,
        source_url="https://wcomp.fnguide.com/x",
    )
    assert parsed.status == "no_values"
    assert parsed.reason == "no_mapped_values"
    assert parsed.value_count == 0
    assert parsed.unmapped_sections == {"w": 1}


def test_every_figure_of_the_invest_fixture_is_stored() -> None:
    parsed = parse_fixture("724900_invest.html", symbol="724900", page="Invest")
    assert parsed.value_count > 0
    assert {f.account_name for f in parsed.statements} >= {"EPS", "DPS"}
    # Nothing is dropped for being unread: the stock-price and retained-earnings
    # rows are stored too (hk 8730, decision dr-8730-1 A).
    assert {f.category for f in parsed.statements} >= {
        "valuation_index",
        "dividend",
    }
    assert any(v.item_name == "이익유보율" for v in parsed.values)
