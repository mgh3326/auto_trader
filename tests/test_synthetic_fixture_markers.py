"""Keep the public provider fixture directories explicitly marked synthetic."""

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
