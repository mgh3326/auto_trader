from __future__ import annotations

import ast
import math
from datetime import date
from pathlib import Path

import numpy as np

from research.usdm_trend_baseline.engine import VariantResult
from research.usdm_trend_baseline.metrics import summarize

PACKAGE = Path(__file__).resolve().parents[3] / "research" / "usdm_trend_baseline"


def _result(days: int) -> VariantResult:
    equity = np.linspace(1.0, 1.5, days)
    zeros = np.zeros(days)
    return VariantResult(
        variant="v1-ewmac-fixed",
        trade_pnl=np.linspace(0.0, 0.6, days),
        funding=np.linspace(0.0, -0.1, days),
        fee=np.linspace(0.0, 0.01, days),
        slippage=np.linspace(0.0, 0.002, days),
        traded_notional=np.linspace(0.0, 3.0, days),
        equity=equity,
        exposure={"BTCUSDT": zeros},
        symbol_trade_pnl={"BTCUSDT": np.linspace(0.0, 0.6, days)},
        symbol_funding={"BTCUSDT": np.linspace(0.0, -0.1, days)},
    )


def test_full_window_return_is_the_compounded_yearly_returns() -> None:
    result = _result(700)
    summary = summarize(result, date(2021, 1, 1))
    yearly = [block["net_return"] for block in summary["by_year"].values()]
    compounded = math.prod(1.0 + r for r in yearly) - 1.0
    assert math.isclose(compounded, summary["full"]["net_return"], rel_tol=1e-9)


def test_funding_share_is_bounded_and_signed_by_the_components() -> None:
    summary = summarize(_result(400), date(2021, 1, 1))
    share = summary["full"]["funding_share_of_abs_pnl"]
    assert -1.0 <= share <= 0.0


def test_static_guard_no_broker_order_db_or_app_imports() -> None:
    forbidden_roots = {
        "app",
        "scripts",
        "sqlalchemy",
        "asyncpg",
        "redis",
        "httpx",
        "taskiq",
    }
    for path in sorted(PACKAGE.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                names = [node.module]
            for name in names:
                assert name.split(".")[0] not in forbidden_roots, (
                    f"{path.name} imports {name}"
                )
