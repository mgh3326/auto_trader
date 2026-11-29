from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from research.orb_replay.cli import _quote_comparison
from research.orb_replay.report import write_shadow_operations
from research.orb_replay.rules import INCOMPLETE_MISSING, session_completeness

ET = ZoneInfo("America/New_York")


def test_shadow_operations_artifact_does_not_contain_pnl(tmp_path: Path) -> None:
    out = tmp_path / "ops"
    day = date(2026, 12, 7)

    write_shadow_operations(
        out,
        start=day,
        through=day,
        scheduled=[day],
        common_sessions=[],
        excluded={"QQQ": [{"session_date": day.isoformat(), "reason": "missing_bars"}]},
        target_sessions=40,
    )

    payload = json.loads((out / "operations.json").read_text(encoding="utf-8"))
    assert payload["pnl_evaluated"] is False
    assert payload["common_complete_count"] == 0
    assert payload["excluded_by_symbol"]["QQQ"][0]["reason"] == "missing_bars"
    assert "daily_capital" not in payload
    assert "signal" not in payload


def test_completeness_check_does_not_require_signal_or_compute_return() -> None:
    assert session_completeness(date(2026, 12, 7), []) == INCOMPLETE_MISSING


def test_quote_comparison_keeps_bar_assumed_price_and_reports_quote_delta() -> None:
    stamp = datetime(2026, 12, 7, 9, 36, tzinfo=ET)
    quote = (stamp, Decimal("101.10"), Decimal("100.90"))

    result = _quote_comparison(quote, Decimal("100"), "ask")

    assert result["quote_price"] == "101.10"
    assert result["bar_assumed_price"] == "100"
    assert Decimal(result["quote_minus_bar_bp"]) == Decimal("110")
    assert result["side"] == "ask"
