from __future__ import annotations

import ast
from pathlib import Path

import pytest

from app.services.upbit_squeeze_shadow import writer
from app.services.upbit_squeeze_shadow.rules import BarState

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[3]


def test_writer_uses_conflict_do_nothing_for_bars_and_outcomes() -> None:
    assert "ON CONFLICT (market, bar_open_at) DO NOTHING" in writer.INSERT_BAR_SQL
    assert "ON CONFLICT (market, bar_open_at) DO NOTHING" in writer.INSERT_OUTCOME_SQL
    assert "first_received_at" in writer.INSERT_BAR_SQL
    assert "sample_eligible" in writer.INSERT_BAR_SQL
    assert "b.sample_eligible" in Path(writer.__file__).read_text()


def test_recorder_and_rules_have_no_broker_order_or_approval_imports() -> None:
    forbidden = (
        "app.services.brokers",
        "app.services.order",
        "app.services.approval",
        "app.models.order",
    )
    paths = [
        ROOT / "app/services/upbit_squeeze_shadow/rules.py",
        ROOT / "app/services/upbit_squeeze_shadow/recorder.py",
        ROOT / "app/services/upbit_squeeze_shadow/writer.py",
        ROOT / "scripts/upbit_squeeze_shadow.py",
    ]
    for path in paths:
        tree = ast.parse(path.read_text())
        imports = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imports.append(node.module or "")
        assert not any(name.startswith(forbidden) for name in imports), path


def test_migration_is_additive_append_only_and_refuses_nonempty_downgrade() -> None:
    path = ROOT / "alembic/versions/20261129_hk7246_upbit_squeeze_shadow.py"
    migration = path.read_text()
    assert 'revision: str = "20261129_hk7246_squeeze"' in migration
    assert len("20261129_hk7246_squeeze") <= 32
    assert 'BARS = "research.upbit_squeeze_shadow_bars"' in migration
    assert 'OUTCOMES = "research.upbit_squeeze_shadow_outcomes"' in migration
    assert "CREATE TABLE {BARS}" in migration
    assert "CREATE TABLE {OUTCOMES}" in migration
    assert 'RECEIPTS = "public.upbit_candle_collection_receipts"' in migration
    assert 'SOURCE_CHECKS = "research.upbit_squeeze_shadow_source_checks"' in migration
    assert "contract-step 7246" in migration
    assert "BEFORE UPDATE OR DELETE" in migration
    assert "BEFORE TRUNCATE" in migration
    assert "GRANT SELECT, INSERT" in migration
    assert "AND missing_reason IS NOT NULL" in migration
    assert "reason IS NOT NULL AND reason = 'collection_miss'" in migration
    assert "reason IS NOT NULL AND reason = 'source_no_trade'" in migration
    assert "cannot drop Upbit squeeze forward evidence: rows exist" in migration
    assert "ON CONFLICT" not in migration


def test_operational_summary_does_not_expose_research_values() -> None:
    from app.services.upbit_squeeze_shadow import recorder

    summary = recorder.operational_summary(
        {"markets": [{"release_events": 4, "outcomes": [1]}]}
    )
    assert summary == {"status": "ok", "markets": 1, "errors": 0}
    assert "release_events" not in str(summary)
    assert "outcomes" not in str(summary)
    cli = (ROOT / "scripts/upbit_squeeze_shadow.py").read_text()
    assert "operational_summary(report)" in cli


def test_cli_rejects_unsupported_market_before_recording() -> None:
    from argparse import ArgumentTypeError

    from scripts.upbit_squeeze_shadow import parse_markets

    with pytest.raises(ArgumentTypeError):
        parse_markets("KRW-BTC,KRW-DOGE")


def test_collector_receipt_and_recorder_market_lock_define_coverage_boundary() -> None:
    root = Path(__file__).resolve().parents[3]
    collector = (root / "app/services/minute_candles/upbit_collector.py").read_text()
    recorder = (root / "app/services/upbit_squeeze_shadow/recorder.py").read_text()
    assert "upbit_candle_collection_receipts" in collector
    assert "await session.commit()" in collector
    assert "pg_advisory_xact_lock" in recorder
    assert "covered_before_at" in recorder


def test_release_uses_persisted_predecessor_and_unknown_breaks_adjacency() -> None:
    from datetime import UTC, datetime, timedelta

    from app.services.upbit_squeeze_shadow.recorder import _release_flags

    start = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    states = [
        BarState(
            start,
            start + timedelta(minutes=15),
            "OFF",
            None,
            None,
            None,
            None,
            None,
            False,
        ),
        BarState(
            start + timedelta(minutes=15),
            start + timedelta(minutes=30),
            "OFF",
            None,
            None,
            None,
            None,
            None,
            False,
        ),
    ]
    releases = _release_flags(
        states, predecessor="ON", predecessor_eligible=True, observed_at=start
    )
    assert releases == [(True, True), (False, True)]

    unknown = BarState(
        start,
        start + timedelta(minutes=15),
        "UNKNOWN",
        "missing_minutes",
        None,
        None,
        None,
        None,
        False,
    )
    assert _release_flags(
        [states[1]],
        predecessor=unknown.state,
        predecessor_eligible=True,
        observed_at=start,
    ) == [(False, True)]
    recorder_source = (
        ROOT / "app/services/upbit_squeeze_shadow/recorder.py"
    ).read_text()
    assert "predecessor=latest.state" in recorder_source
    assert _release_flags(
        [states[1]],
        predecessor="ON",
        predecessor_eligible=False,
        observed_at=start,
    ) == [(False, True)]


def test_late_backfill_is_not_a_prospective_release() -> None:
    from datetime import UTC, datetime, timedelta

    from app.services.upbit_squeeze_shadow.recorder import _release_flags

    start = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    off = BarState(
        start, start + timedelta(minutes=15), "OFF", None, None, None, None, None, False
    )
    assert _release_flags(
        [off],
        predecessor="ON",
        predecessor_eligible=True,
        observed_at=off.close_at + timedelta(minutes=60),
    ) == [(False, False)]
    recorder_source = (
        ROOT / "app/services/upbit_squeeze_shadow/recorder.py"
    ).read_text()
    assert '"sample_eligible": sample_eligible' in recorder_source
    assert (
        "AND b.sample_eligible"
        in (ROOT / "app/services/upbit_squeeze_shadow/writer.py").read_text()
    )


def test_late_minute_does_not_rewrite_first_seen_unknown_bar() -> None:
    from datetime import UTC, datetime, timedelta

    from app.services.upbit_squeeze_shadow.recorder import _preserve_recorded_unknown
    from app.services.upbit_squeeze_shadow.rules import Bar15m

    opened = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    complete = Bar15m(opened, opened + timedelta(minutes=15), 1, 1, 1, 1, True)
    (kept,) = _preserve_recorded_unknown([complete], {opened: "missing_minutes"})
    assert kept.complete is False and kept.close is None
    source = (ROOT / "app/services/upbit_squeeze_shadow/recorder.py").read_text()
    assert "_preserve_recorded_unknown(bars, persisted_unknown)" in source


def test_warmup_unknown_remains_complete_input_on_next_run() -> None:
    from datetime import UTC, datetime, timedelta
    from decimal import Decimal

    from app.services.upbit_squeeze_shadow.recorder import _preserve_recorded_unknown
    from app.services.upbit_squeeze_shadow.rules import Bar15m, evaluate_states

    bars = [
        Bar15m(
            start,
            start + timedelta(minutes=15),
            Decimal("100"),
            Decimal("100.01"),
            Decimal("99.99"),
            Decimal("100"),
            True,
        )
        for start in [
            datetime(2026, 11, 29, tzinfo=UTC) + timedelta(minutes=15 * index)
            for index in range(100)
        ]
    ]
    reasons = {bars[-1].open_at: "warmup_short"}
    retained = _preserve_recorded_unknown(bars, reasons)
    assert all(bar.complete for bar in retained)
    assert evaluate_states(retained)[-1].state == "ON"
