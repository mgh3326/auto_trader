"""Regenerate the compact, invented FnGuide parser fixtures."""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).parent


def chart(rows: list[dict], labels: list[dict]) -> str:
    return json.dumps({"header": labels, "data": rows}, ensure_ascii=False)


def page(code: str, name: str, body: str, page_name: str = "컨센서스") -> str:
    return (
        '<!doctype html><html><head><meta charset="utf-8"><title>'
        f"{name}({code}) | {page_name}</title></head><body><h1>{name}</h1>"
        f"<script>{body}</script></body></html>\n"
    )


def consensus(code: str, *, empty: bool = False) -> str:
    labels = [
        {"ID": "ACC_NM", "NM": "2026/11/25", "DIGIT": 0},
        {"ID": "VAL1", "NM": "당기순이익", "DIGIT": 0},
        {"ID": "VAL2", "NM": "1개월전", "DIGIT": 0},
        {"ID": "VAL3", "NM": "3개월전", "DIGIT": 0},
        {"ID": "VAL4", "NM": "6개월전", "DIGIT": 0},
        {"ID": "VAL5", "NM": "1년전", "DIGIT": 0},
    ]
    if empty:
        rows = [
            {
                "ACC_NM": "목표주가",
                "UNIT": "(원)",
                "DIGIT": 0,
                "VAL1": "-",
                "VAL2": "-",
                "VAL3": "-",
                "VAL4": "-",
                "VAL5": "-",
            }
        ]
        body = (
            f"cnsTrend: {chart(rows, labels)}; "
            f"perforTrend: {chart([{'NAME': '합성 지표', 'VAL1': '125'}], labels)};"
        )
        return page(code, "테스트종목C", body)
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
            "ACC_NM": "투자의견(점수)",
            "UNIT": "",
            "DIGIT": 2,
            "VAL1": "3.75",
            "VAL2": "3.50",
            "VAL3": "3.80",
            "VAL4": "3.60",
            "VAL5": "3.25",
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
    ]
    body = ";\n".join(
        f"{key}: {chart(rows, labels)}"
        for key in ("perforTrend", "perforTrendChart", "cnsTrendChart", "cnsTrend")
    )
    reports = [
        {
            "DT": "2026/11/24",
            "CMP_CD": code,
            "RPT_ID": 700001,
            "RPT_TITLE": "테스트종목 전망 점검",
            "COMMENT": "가상 실적 가정을 바탕으로 한 예시 보고서입니다.",
            "CMP_NM_KOR": "테스트종목A",
            "BRK_NM_KOR": "가상증권",
            "ANL_NM_KOR": "홍길동",
        },
        {
            "DT": "2026/11/24",
            "CMP_CD": code,
            "RPT_ID": 700002,
            "RPT_TITLE": "테스트종목 전망 점검",
            "COMMENT": "중복 제거 확인용 가상 보고서입니다.",
            "CMP_NM_KOR": "테스트종목A",
            "BRK_NM_KOR": "가상증권",
            "ANL_NM_KOR": "홍길동",
        },
    ]
    body += "; reports: " + json.dumps(reports, ensure_ascii=False)
    return page(code, "테스트종목A", body)


def invest() -> str:
    stock = [
        {
            "NAME": "주가",
            "ETC": "최고",
            "ROW": "1",
            "SEQ": "1",
            "UNIT": "(원)",
            "VAL1": "12,345",
        }
    ]
    value_index = [
        {"NAME": "EPS", "GRP_CD": "3", "UNIT": "(원)", "VAL1": "1,234"},
    ]
    dividend = [
        {"NAME": "이익유보율", "VAL1": "321.50"},
        {"NAME": "DPS", "VAL1": "1,250"},
    ]
    body = (
        "invStockIndex: "
        + chart(stock, [{"ID": "VAL1", "NM": "2024/12", "DIGIT": 0}])
        + "; invValueIndex: "
        + chart(value_index, [{"ID": "VAL1", "NM": "2024/12", "DIGIT": 0}])
        + "; invDividend: "
        + chart(dividend, [{"ID": "VAL1", "NM": "2024/12", "DIGIT": 2}])
    )
    return page("724900", "테스트종목A", body, "투자지표")


def main() -> None:
    (ROOT / "005930_consensus.html").write_text(consensus("724900"), encoding="utf-8")
    (ROOT / "000660_consensus.html").write_text(consensus("724901"), encoding="utf-8")
    (ROOT / "028300_consensus.html").write_text(
        consensus("724902", empty=True), encoding="utf-8"
    )
    (ROOT / "005930_invest.html").write_text(invest(), encoding="utf-8")


if __name__ == "__main__":
    main()
