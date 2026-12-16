from __future__ import annotations

from pathlib import Path

import pytest

from research.upbit_support_ladder import config as ladder_config

pytestmark = pytest.mark.unit

PINE_ROOT = Path(__file__).resolve().parents[3] / "research" / "tradingview" / "pine"

#: file -> (AT source paths, AT constants tokens) that the header must carry.
HEADERS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "level_plan_v1.pine": (
        (
            "app/services/level_plans/rules.py",
            "app/services/level_plans/vocabulary.py",
            "level-plan-v1",
        ),
        (
            "MIN_HISTORY_BARS=20",
            "LOOKBACK_BARS=60",
            "ATR_PERIOD=14",
            "SWING_SPAN=2",
            "ENTRY_ATR_FRACTION=0.5",
            "SUPPORT_ATR_FALLBACK=2",
            "TARGET_ATR_FALLBACK=3",
            "MAX_RISK_FRACTION_EQUITY=0.08",
            "MAX_RISK_FRACTION_CRYPTO=0.15",
            "MIN_TARGET_RETURN_EQUITY=0.02",
            "MIN_TARGET_RETURN_CRYPTO=0.015",
            "EQUITY_EXPIRY_SESSIONS=5",
            "CRYPTO_EXPIRY_DAYS=3",
            "DEFAULT_BUDGET_KR=1500000",
            "DEFAULT_BUDGET_US=1000",
            "DEFAULT_BUDGET_UPBIT=100000",
            "DEFAULT_BUDGET_BINANCE=100",
            "UPBIT_KRW_MIN_ORDER_KRW=5000",
            "BINANCE_MIN_NOTIONAL_USDT=5",
        ),
    ),
    "trend_tsmom_v1.pine": (
        (
            "app/services/brokers/binance/trend/strategy.py",
            "app/services/brokers/binance/trend/constants.py",
            "app/services/brokers/binance/trend/sizing.py",
            "TREND-TSMOM-v1",
        ),
        (
            "SEAL_LOOKBACK_DAYS=60",
            "SEAL_HARD_STOP_FRACTION=0.10",
            "TIME_EXIT_DAYS=30",
            "SIGMA_STAR=0.60",
            "EWMA_SPAN_DAYS=20",
            "ANNUALISATION_DAYS=365",
            "LEG_NOTIONAL_CAP_USDT=60",
        ),
    ),
    "kr_swing_200d.pine": (
        (
            "research/kr_swing/config.py",
            "research/kr_swing/signals.py",
            "research/kr_swing/outcomes.py",
            "kr-swing-200d-v1",
        ),
        (
            "BREAKOUT_LOOKBACK=200",
            "SMA_SHORT=20",
            "SMA_MID=60",
            "SMA_LONG=120",
            "TV_WINDOW=20",
            "TV_FLOOR_KRW=3000000000",
            "ENTRY_CAP=1.03",
            "TARGET=0.10",
            "STOP=0.07",
            "WINDOW=20",
            "ROUND_TRIP_COST=0.0025",
        ),
    ),
    "upbit_support_ladder.pine": (
        (
            "research/upbit_support_ladder/config.py",
            "research/upbit_support_ladder/events.py",
            "research/upbit_support_ladder/arms.py",
        ),
        tuple(f"{k}={v}" for k, v in ladder_config.constants_pairs()),
    ),
    "rsi_band_reentry.pine": (
        (
            "app/services/upbit_krw_strategy/signals.py",
            "app/services/upbit_krw_strategy/exits.py",
            "app/services/upbit_krw_strategy/constants.py",
            "upbit-krw-shadow-v1",
        ),
        (
            "LOOKBACK_DAYS=60",
            "RSI_PERIOD=14",
            "PULLBACK_RSI_MAX=40",
            "HARD_STOP_FRACTION=0.10",
            "TIME_STOP_DECISION_SLOTS=30",
            "REENTRY_BAN_DAYS=8",
            "REENTRY_BAN_LOSS_FRACTION=0.045",
            "LEG_NOTIONAL_CAP_KRW=480000",
            "SIGMA_STAR=0.60",
            "EWMA_SPAN_DAYS=20",
            "ANNUALISATION_DAYS=365",
            "MIN_ORDER_KRW=5000",
            "MIN_ENTRY_NOTIONAL_KRW=50000",
        ),
    ),
}


def _header(text: str) -> str:
    lines: list[str] = []
    for line in text.splitlines():
        if line.startswith("strategy("):
            break
        lines.append(line)
    return "\n".join(lines)


def _pine_files() -> list[Path]:
    return sorted(PINE_ROOT.glob("*.pine"))


def test_the_expected_pine_files_exist() -> None:
    assert [path.name for path in _pine_files()] == sorted(
        [*HEADERS, "practice_overlay.pine"]
    )


@pytest.mark.parametrize("name", sorted(HEADERS))
def test_header_names_the_at_source_and_constants(name: str) -> None:
    text = (PINE_ROOT / name).read_text(encoding="utf-8")
    assert text.splitlines()[0] == "//@version=6"
    header = _header(text)
    assert header, "a Pine strategy needs a header comment block"
    source_lines = [
        line for line in header.splitlines() if line.startswith("// AT-SOURCE:")
    ]
    assert source_lines, f"{name} header has no AT-SOURCE line"
    constant_lines = [
        line for line in header.splitlines() if line.startswith("// AT-CONSTANTS:")
    ]
    assert len(constant_lines) == 1, f"{name} needs one AT-CONSTANTS line"
    rule_lines = [
        line for line in header.splitlines() if line.startswith("// AT-RULE:")
    ]
    assert len(rule_lines) == 1, f"{name} needs one AT-RULE line"
    sources, constants = HEADERS[name]
    source_text = "\n".join(source_lines)
    for source in sources:
        assert source in source_text, f"{name} header is missing source {source}"
    for token in constants:
        assert token in constant_lines[0], f"{name} header is missing {token}"


@pytest.mark.parametrize("name", sorted(HEADERS))
def test_header_says_the_fills_are_virtual(name: str) -> None:
    header = _header((PINE_ROOT / name).read_text(encoding="utf-8"))
    assert "virtual" in header.lower()
    assert "not broker fills" in header.lower()
