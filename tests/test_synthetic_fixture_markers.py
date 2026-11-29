"""Keep the public provider fixture directories explicitly marked synthetic."""

import ast
import json
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[1]
SYNTHETIC_DIRS = (
    "tests/services/fnguide_consensus/fixtures",
    "tests/fixtures/naver_research",
    "tests/fixtures/naver_research/2026-11-26",
    "tests/fixtures/naver_research/2026-11-27",
    "tests/fixtures/naver_valuation",
    "tests/fixtures/naver_valuation/2026-11-27",
    "tests/fixtures/naver_sessions",
    "tests/fixtures/naver_stock",
    "tests/fixtures/investor_flow",
    "tests/fixtures/kr_trading_flags",
    "tests/fixtures/tvscreener",
    "tests/fixtures/tvscreener_economic_calendar",
    "tests/fixtures/news_ingestor",
    "tests/fixtures/upbit_intraday_shadow",
    "tests/fixtures/upbit_intraday_shadow/2026-11-25",
)
MARKER = "SYNTHETIC — invented values; shape mirrors "


@pytest.mark.parametrize("relative_dir", SYNTHETIC_DIRS)
def test_fixture_directory_readme_marks_synthetic(relative_dir: str) -> None:
    readme = REPO / relative_dir / "README.md"
    assert readme.is_file(), relative_dir
    assert MARKER in readme.read_text(encoding="utf-8"), relative_dir
    assert "; not a capture." in readme.read_text(encoding="utf-8"), relative_dir


def test_naver_valuation_replaces_nested_capture_values() -> None:
    valuation_dir = REPO / "tests/fixtures/naver_valuation/2026-11-27"
    integration = json.loads((valuation_dir / "integration_005930.json").read_text())
    assert [row["foreignerPureBuyQuant"] for row in integration["dealTrendInfos"]] == [
        "+100",
        "-101",
        "+102",
        "-103",
        "+104",
    ]
    assert [row["tit"] for row in integration["researches"]] == [
        "가상 리서치 제목 1",
        "가상 리서치 제목 2",
        "가상 리서치 제목 3",
        "가상 리서치 제목 4",
        "가상 리서치 제목 5",
    ]
    assert {row["bnm"] for row in integration["researches"]} == {"가상증권"}
    assert [row["closePrice"] for row in integration["industryCompareInfo"]] == [
        "1,200",
        "1,300",
        "1,400",
        "1,500",
        "1,600",
        "1,700",
    ]
    basic = json.loads((valuation_dir / "basic_005930.json").read_text())
    assert basic["overMarketPriceInfo"]["overPrice"] == "12,750"
    assert basic["overMarketPriceInfo"]["compareToPreviousClosePrice"] == "250"
    assert basic["overMarketPriceInfo"]["fluctuationsRatio"] == "2.00"


def test_naver_research_metadata_replaces_capture_values() -> None:
    research = json.loads(
        (
            REPO / "tests/fixtures/naver_research/2026-11-27/detail-industry-47246.json"
        ).read_text()
    )
    assert research["analystName"] == "가상애널리스트"
    assert research["readCount"] == "17"


def test_naver_stock_financial_values_are_invented() -> None:
    stock = json.loads(
        (
            REPO
            / "tests/fixtures/naver_stock/domestic_stock_default_down_2026-11-24.json"
        ).read_text()
    )
    assert stock[0]["frgnHoldCnt"] == "10000"
    assert stock[0]["listedStockCnt"] == "1000000"
    assert stock[0]["marketSum"] == "12500000.0"


def test_economic_calendar_db_test_uses_the_synthetic_fixture_id() -> None:
    rows = json.loads(
        (
            REPO
            / "tests/fixtures/tvscreener_economic_calendar/economic_calendar_2026-11-26_27.json"
        ).read_text()
    )
    synthetic_rate = next(
        row["id"]
        for row in rows
        if row["country"] == "KR" and row["title"] == "Synthetic event 01"
    )
    db_test = ast.parse(
        (REPO / "tests/services/market_events/test_economic_calendar_db.py").read_text()
    )
    rate_id = next(
        ast.literal_eval(node.value)
        for node in db_test.body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "KR_RATE_ID"
            for target in node.targets
        )
    )
    assert rate_id == synthetic_rate
