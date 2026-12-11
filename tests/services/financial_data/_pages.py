"""Invented FnGuide pages for the hk 8730 tests (no network, no real figures)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from typing import Any

from app.services.fnguide_consensus.parser import ParsedPage, parse_page

OBSERVED = date(2026, 12, 10)
FETCHED = datetime(2026, 12, 10, 7, 0, tzinfo=UTC)

#: label sets of the Finance and Invest pages
FIN_HEADER = [
    {"CD": "VAL1", "LINE": "0", "YYMM": "2023/12"},
    {"CD": "VAL2", "LINE": "0", "YYMM": "2024/12"},
    {"CD": "VAL3", "LINE": "0", "YYMM": "2025/12"},
    {"CD": "VAL4", "LINE": "1", "YYMM": "2026/09 (최근분기)"},
    {"CD": "VAL5", "LINE": "0", "YYMM": "2025/09 (전년동기)"},
    {"CD": "VAL6", "LINE": "0", "YYMM": "전년동기대비(%)"},
]
BAL_HEADER = FIN_HEADER[:4]
INV_HEADER = [
    {"CD": "VAL1", "YYMM": "2022/12"},
    {"CD": "VAL2", "YYMM": "2023/12"},
    {"CD": "VAL3", "YYMM": "2024/12"},
    {"CD": "VAL4", "YYMM": "2025/12"},
    {"CD": "VAL5", "YYMM": "2026/09"},
]
DIV_HEADER = [
    {"CD": f"VAL{i}", "NM": f"{2020 + i}/12"} for i in range(1, 6)
]  # 2021/12 .. 2025/12


def fin_row(
    name: str,
    code: str,
    seq: int,
    values: list[str | None],
    *,
    level: int = 0,
    parent: str | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "LVL": str(level),
        "SEQ": str(seq),
        "NAME": name,
        "UNIT": None,
        "DIGIT": "0",
        "AC_CODE": code,
        "P_AC_CODE": parent,
    }
    row.update({f"VAL{i}": v for i, v in enumerate(values, 1)})
    return row


def inv_row(
    name: str, group: int, seq: int, values: list[str | None], unit: str | None = None
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "LVL": "1",
        "GRP_CD": str(group),
        "SEQ": str(seq),
        "NAME": name,
        "UNIT": unit,
        "DIGIT": "2",
    }
    row.update({f"VAL{i}": v for i, v in enumerate(values, 1)})
    return row


def chart(key: str, header: list[dict], rows: list[dict]) -> str:
    return f"{key}: " + json.dumps({"header": header, "data": rows}, ensure_ascii=False)


def html(code: str, name: str, charts: list[str]) -> str:
    return (
        f"<html><head><title>{name}({code}) | 기업정보</title></head><body><script>"
        + ";\n".join(charts)
        + ";</script></body></html>"
    )


def parse(text: str, code: str, page: str) -> ParsedPage:
    return parse_page(
        text,
        symbol=code,
        page=page,
        observed_date=OBSERVED,
        fetched_at=FETCHED,
        source_url=f"https://wcomp.fnguide.com/CompanyInfo/{page}?cmp_cd={code}",
    )


def finance_page(
    code: str = "724900",
    *,
    skip_balance_quarter: bool = False,
    null_cash_2023: bool = True,
    interim: bool = True,
) -> str:
    """A Finance page. Figures are invented; relations between them are plausible."""
    income_header = FIN_HEADER if interim else FIN_HEADER[:3]
    balance_header = BAL_HEADER if interim else BAL_HEADER[:3]

    def cols(annual: list[str | None], latest: list[str | None]) -> list[str | None]:
        return annual + latest if interim else annual

    income = [
        fin_row(
            "매출액(수익)",
            "200000",
            1,
            cols(["2000.00", "2400.00", "2800.00"], ["2200.00", "1600.00", "37.50"]),
        ),
        fin_row(
            "매출총이익",
            "200810",
            3,
            cols(["700.00", "900.00", "1000.00"], ["800.00", "560.00", "42.86"]),
            level=1,
        ),
        fin_row(
            "영업이익",
            "201370",
            10,
            cols(["100.00", "250.00", "300.00"], ["320.00", "200.00", "60.00"]),
        ),
        fin_row(
            "(지배주주지분)당기순이익",
            "203180",
            53,
            cols(["80.00", "190.00", "230.00"], ["250.00", "150.00", "66.67"]),
        ),
        fin_row(
            "당기순이익",
            "203170",
            52,
            cols(["85.00", "200.00", "240.00"], ["260.00", "155.00", "67.74"]),
        ),
        fin_row(
            "법인세비용차감전계속사업이익",
            "203120",
            46,
            cols(["110.00", "260.00", "310.00"], ["330.00", "210.00", "57.14"]),
        ),
        fin_row(
            "법인세비용",
            "203130",
            47,
            cols(["25.00", "60.00", "70.00"], ["70.00", "55.00", "27.27"]),
        ),
        fin_row(  # a line with no figure at all is never stored
            "    기타원가성비용",
            "290750",
            8,
            cols([None, None, None], [None, None, None]),
            level=2,
            parent="200820",
        ),
    ]
    balance = [
        fin_row("자산총계", "110000", 1, ["4000.00", "4400.00", "4800.00", "5200.00"]),
        fin_row(
            "지배주주지분", "120010", 66, ["2000.00", "2200.00", "2400.00", "2600.00"]
        ),
        fin_row("자본총계", "120000", 65, ["2050.00", "2250.00", "2450.00", "2650.00"]),
        fin_row("부채총계", "130000", 32, ["1950.00", "2150.00", "2350.00", "2550.00"]),
        fin_row("유동자산", "112830", 2, ["1900.00", "2000.00", "2100.00", "2300.00"]),
        fin_row("유동부채", "131580", 33, ["1000.00", "1100.00", "1150.00", "1300.00"]),
        fin_row(
            "현금및현금성자산",
            "190650",
            16,
            ["500.00", "520.00", "540.00", "600.00"],
        ),
        fin_row("단기차입금", "131650", 35, ["100.00", "110.00", "120.00", "130.00"]),
        fin_row(
            "장기차입금",
            "190760",
            51,
            [None if null_cash_2023 else "10.00", "20.00", "30.00", "40.00"],
        ),
        fin_row("사채", "190710", 50, ["50.00", "45.00", "40.00", "35.00"]),
        fin_row("유동성장기부채", "190940", 36, ["60.00", "55.00", "50.00", "45.00"]),
    ]
    if skip_balance_quarter:
        balance = [{**r, "VAL4": None} for r in balance]
    cashflow = [
        fin_row(
            "영업활동으로인한현금흐름",
            "400000",
            1,
            ["300.00", "400.00", "500.00", "480.00"],
        )
    ]
    charts = [
        chart("finIncome", income_header, income),
        chart("finBalance", balance_header, balance),
        chart("finCashFlow", balance_header, cashflow),
        # transposed chart layout of the same figures: not stored
        chart(
            "finBalanceMajorChart",
            [
                {"ID": "TRD_DT", "NM": "일자", "DIGIT": "-1"},
                {"ID": "VAL1", "NM": "자산총계", "DIGIT": "2"},
            ],
            [{"TRD_DT": "2025/12", "VAL1": "4800.00"}],
        ),
    ]
    return html(code, "테스트종목", charts)


def invest_page(code: str = "724900") -> str:
    value_index = [
        inv_row("EPS", 3, 3, ["8.00", "9.00", "20.00", "24.00", "18.00"], "(원)"),
        inv_row("EBITDA", 3, 4, ["150.00", "380.00", "450.00", "470.00", "390.00"]),
        inv_row("EV/EBITDA", 5, 20, ["9.10", "8.20", "7.90", "7.40", "7.00"]),
        inv_row("FCF", 4, 11, ["60.00", "90.00", "120.00", "130.00", "100.00"]),
        inv_row("CAPEX", 4, 12, ["140.00", "150.00", "160.00", "170.00", "150.00"]),
        inv_row("매출액", 1, 1, ["2000.00", "2400.00", "2800.00", "3000.00", "560.00"]),
        # the same name in another group must not be mixed with group 1
        inv_row("매출액", 2, 2, ["1.00", "2.00", "3.00", "4.00", "5.00"]),
        inv_row(
            "당기순이익(지배)", 1, 5, ["80.00", "190.00", "230.00", "300.00", "150.00"]
        ),
        inv_row(
            "자본총계(지배)",
            1,
            6,
            ["2000.00", "2200.00", "2400.00", "2600.00", "2650.00"],
        ),
    ]
    dividend = [
        {
            "NM": "DPS",
            "VAL1": "1,444",
            "VAL2": "1,444",
            "VAL3": "1,444",
            "VAL4": "1,446",
            "VAL5": "1,668",
        },
        {
            "NM": "배당성향",
            "VAL1": "25.00",
            "VAL2": "17.92",
            "VAL3": "67.78",
            "VAL4": "29.18",
            "VAL5": "25.10",
        },
    ]
    stock = [
        {
            "NM": "주가",
            "ETC": "최고",
            "ROW": "1",
            "SEQ": "1",
            "UNT": "(원)",
            "VAL1": "79,800",
            "VAL2": "78,500",
            "VAL3": "88,800",
            "VAL4": "121,200",
            "VAL5": "339,000",
        }
    ]
    charts = [
        chart("invValueIndex", INV_HEADER, value_index),
        chart("invDividend", DIV_HEADER, dividend),
        chart("invStockIndex", INV_HEADER, stock),
        chart(
            "invStyleChart",
            [{"ID": "NM", "NM": "팩터명", "DIGIT": "-1"}, {"ID": "VAL1", "NM": "x"}],
            [{"NM": "베타", "VAL1": "0.38"}],
        ),
    ]
    return html(code, "테스트종목", charts)


def consensus_page(code: str = "724900") -> str:
    header = [
        {"ID": "ACC_NM", "NM": "2026/12/10", "DIGIT": 0},
        {"ID": "VAL1", "NM": "당기순이익", "DIGIT": 0},
        {"ID": "VAL2", "NM": "1개월전", "DIGIT": 0},
        {"ID": "VAL3", "NM": "3개월전", "DIGIT": 0},
        {"ID": "VAL4", "NM": "6개월전", "DIGIT": 0},
        {"ID": "VAL5", "NM": "1년전", "DIGIT": 0},
    ]
    rows = [
        {
            "ACC_NM": "목표주가",
            "UNIT": "(원)",
            "DIGIT": 0,
            "VAL1": "12345.67",
            "VAL2": "12000.00",
            "VAL3": "11800.50",
            "VAL4": "11000.00",
            "VAL5": "9800.25",
        },
        {
            "ACC_NM": "EPS",
            "UNIT": "(원)",
            "DIGIT": 2,
            "VAL1": "1250.00",
            "VAL2": "-",
            "VAL3": "1200.00",
            "VAL4": "1150.00",
            "VAL5": "1000.00",
        },
        {
            "ACC_NM": "투자의견(점수)",
            "UNIT": "",
            "DIGIT": 2,
            "VAL1": "3.75",
            "VAL2": "3.50",
            "VAL3": "3.80",
            "VAL4": "3.60",
            "VAL5": "3.25",
        },
    ]
    return html(code, "테스트종목", [chart("perforTrend", header, rows)])


def natural_rows(legacy_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Facts (as the screener functions read them) from provider-layout cell dicts.

    A test that spells a scenario in the provider's own column layout - ``section``,
    ``column_key``, ``column_label`` - goes through the same mapping the collector uses.
    """
    from types import SimpleNamespace

    from app.services.financial_data.facts import cells_to_facts

    cells = [
        SimpleNamespace(
            section=row["section"],
            item_name=row["item_name"],
            item_code=row.get("item_code", ""),
            item_qualifier=row.get("item_qualifier", ""),
            column_key=row["column_key"],
            column_label=row["column_label"],
            value_text=row["value_text"],
            value_reason=None if row["value_text"] is not None else "missing",
            unit=None,
            digit=None,
            line_level=None,
            parent_account_code=None,
        )
        for row in legacy_rows
    ]
    return [
        {
            "category": f.category,
            "account_name": f.account_name,
            "account_group": f.account_group,
            "period_end": f.period_end,
            "period_scope": f.period_scope,
            "value": f.value,
        }
        for f in cells_to_facts(cells).statements
    ]
