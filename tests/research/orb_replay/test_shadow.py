from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from research.orb_replay.cli import _quote_comparison
from research.orb_replay.report import (
    build_result,
    render_markdown,
    write_shadow_operations,
)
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


def test_shadow_report_pins_manifest_look_and_separates_targets() -> None:
    result = build_result(
        period="shadow",
        start=date(2026, 12, 7),
        end=date(2027, 2, 1),
        sessions=[],
        results={},
        shadow_metadata={
            "valid_sessions": [],
            "required_valid_sessions": 40,
            "scheduled_sessions_examined": 40,
            "first_received_at": "unavailable",
            "data_latency_ms": "unavailable",
            "detection_target_bp_per_day": "7",
            "decision_threshold_bp_per_day": "2",
        },
        experiment_metadata={
            "hypothesis_id": "HK-7245-ORB",
            "manifest_sha256": "a" * 64,
            "test_look": 1,
            "cumulative_k": 1,
        },
    )

    markdown = render_markdown(result)

    assert "Experiment-Manifest-Sha256: " + "a" * 64 in markdown
    assert "Experiment-Test-Look: yes" in markdown
    assert "cumulative k=1" in markdown
    assert "detection target: +7 bp/day" in markdown
    assert "decision threshold: +2 bp/day after costs" in markdown
