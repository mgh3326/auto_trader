from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from app.services.upbit_squeeze_shadow import writer

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[3]


def test_writer_uses_conflict_do_nothing_for_bars_and_outcomes() -> None:
    assert "ON CONFLICT (market, bar_open_at) DO NOTHING" in writer.INSERT_BAR_SQL
    assert "ON CONFLICT (market, bar_open_at) DO NOTHING" in writer.INSERT_OUTCOME_SQL
    assert "first_received_at" in writer.INSERT_BAR_SQL
    assert "sample_eligible" in writer.INSERT_BAR_SQL
    assert "upbit_squeeze_shadow_admissions" in Path(writer.__file__).read_text()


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


def test_v4_migration_moves_only_the_cutoff_and_window_end() -> None:
    from app.services.upbit_squeeze_shadow import recorder

    path = ROOT / "alembic/versions/20261129_hk7303_squeeze_v4.py"
    migration = path.read_text()
    assert 'revision: str = "20261129_hk7303_squeeze_v4"' in migration
    assert (
        'down_revision: str | Sequence[str] | None = "20261129_hk7266_squeeze_timing"'
        in (migration)
    )
    assert "# expand-contract: contract-step 7303" in migration
    assert 'V4_ACTIVATION_CUTOFF = "2026-12-01 00:00:00+00"' in migration
    assert 'V4_WINDOW_END = "2027-02-01 00:00:00+00"' in migration
    assert 'EARLIEST_START = "2026-11-29 00:00:00+00"' in migration
    assert recorder.ACTIVATION_CUTOFF.strftime("%Y-%m-%d %H:%M:%S+00") == (
        "2026-12-01 00:00:00+00"
    )
    assert recorder.WINDOW_END.strftime("%Y-%m-%d %H:%M:%S+00") == (
        "2027-02-01 00:00:00+00"
    )
    # The v3 migration stays untouched: it is the history the v4 downgrade restores.
    v3 = (ROOT / "alembic/versions/20261129_hk7266_squeeze_timing.py").read_text()
    assert "2027-01-24 00:00:00+00" in v3
    assert "DROP CONSTRAINT ck_upbit_squeeze_shadow_closure_window" in migration
    assert "DROP CONSTRAINT ck_upbit_squeeze_shadow_admissions_window" in migration
    assert "restore the 2027-01-24" in migration


def test_v4_admissions_predicate_keeps_bar_timing_clauses_both_ways() -> None:
    import runpy

    path = ROOT / "alembic/versions/20261129_hk7303_squeeze_v4.py"
    ns = runpy.run_path(str(path))
    for end in (ns["V4_WINDOW_END"], ns["V3_WINDOW_END"]):
        predicate = ns["_admissions_predicate"](end)
        assert "received_at >= bar_open_at + interval '15 minutes'" in predicate
        assert "received_at < bar_open_at + interval '30 minutes'" in predicate
        assert "received_at >= TIMESTAMPTZ '2026-11-29 00:00:00+00'" in predicate
        assert f"received_at < TIMESTAMPTZ '{end}'" in predicate
    # Upgrade drops the v3 combined CHECK by its window literal, then re-adds the
    # full predicate with the v4 end; downgrade restores the v3 predicate.
    assert ns["_admissions_predicate"](ns["V4_WINDOW_END"]) != (
        ns["_admissions_predicate"](ns["V3_WINDOW_END"])
    )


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
    assert "upbit_minute_collection_coverage" in collector
    assert "await session.commit()" in collector
    assert "pg_advisory_xact_lock" in recorder
    assert "range_agg(tstzrange(covered_from, covered_until" in recorder


def test_exact_coverage_end_and_preceding_minute() -> None:
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from app.services.upbit_squeeze_shadow.recorder import _covers

    at = datetime(2026, 11, 29, 12, 15, tzinfo=UTC)
    minute = timedelta(minutes=1)
    hour = timedelta(hours=1)
    intervals = [SimpleNamespace(covered_from=at - minute, covered_until=at + hour)]
    assert _covers(intervals, at - minute, at + hour)
    assert not _covers(intervals, at - 2 * minute, at + hour)
    assert not _covers(intervals, at - minute, at + hour + minute)


def test_manifest_matches_closed_sample_predicates() -> None:
    from datetime import UTC, datetime, timedelta

    from app.services.upbit_squeeze_shadow import recorder
    from app.services.upbit_squeeze_shadow.rules import BAR

    manifest = json.loads(
        (ROOT / "research/experiments/manifests/hk-7246-upbit-squeeze.json").read_text()
    )
    pending = manifest["sample_predicates"]
    assert (
        datetime.fromisoformat(pending["earliest_start_inclusive"])
        == recorder.EARLIEST_START
    )
    assert datetime.fromisoformat(pending["end_exclusive"]) == recorder.WINDOW_END
    assert (
        datetime.fromisoformat(manifest["hashes"]["activation_cutoff"])
        == recorder.ACTIVATION_CUTOFF
    )
    # An activation at the cutoff leaves at least the eight complete weeks.
    assert recorder.WINDOW_END - recorder.ACTIVATION_CUTOFF >= recorder.MINIMUM_WEEKS
    assert recorder.ACTIVATION_CUTOFF > recorder.EARLIEST_START
    assert recorder.MINIMUM_WEEKS == timedelta(weeks=pending["minimum_complete_weeks"])
    assert recorder.MINIMUM_RELEASES == pending["minimum_eligible_krw_btc_releases"]
    assert BAR == timedelta(
        minutes=pending["decision_deadline_minutes_after_close_exclusive"]
    )
    assert recorder.LABEL_DURATION == timedelta(
        minutes=pending["label_duration_minutes"]
    )
    assert recorder.EARLIEST_START.tzinfo == UTC


def test_late_minute_does_not_rewrite_first_seen_unknown_bar() -> None:
    from datetime import UTC, datetime, timedelta

    from app.services.upbit_squeeze_shadow.recorder import _preserve_recorded_unknown
    from app.services.upbit_squeeze_shadow.rules import Bar15m

    opened = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    complete = Bar15m(opened, opened + timedelta(minutes=15), 1, 1, 1, 1, True)
    (kept,) = _preserve_recorded_unknown([complete], {opened: "missing_minutes"})
    assert kept.complete is False and kept.close is None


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


def test_first_candidate_includes_the_bar_closing_at_activation_boundary() -> None:
    from datetime import timedelta

    from app.services.upbit_squeeze_shadow.recorder import (
        EARLIEST_START,
        _first_decision_open,
    )

    quarter = timedelta(minutes=15)
    assert _first_decision_open(EARLIEST_START) == EARLIEST_START - quarter
    assert (
        _first_decision_open(EARLIEST_START + timedelta(minutes=1))
        == EARLIEST_START - quarter
    )
    assert _first_decision_open(EARLIEST_START + quarter) == EARLIEST_START


@pytest.mark.asyncio
async def test_recorder_confirms_admission_only_after_committing_decisions(
    monkeypatch,
) -> None:
    from types import SimpleNamespace

    from app.services.upbit_squeeze_shadow import recorder

    operations = []

    class Session:
        async def execute(self, statement, params=None):
            if "SELECT clock_timestamp()" in str(statement):
                return SimpleNamespace(scalar_one=lambda: recorder.EARLIEST_START)
            return SimpleNamespace(scalar_one_or_none=lambda: None)

        async def commit(self):
            operations.append("commit")

    async def admit(session, *, markets):
        operations.append("admit")

    monkeypatch.setattr(writer, "admit_committed", admit, raising=False)
    await recorder.run_once(Session(), markets=["KRW-BTC"], commit=True)
    assert operations == ["commit", "admit", "commit"]
