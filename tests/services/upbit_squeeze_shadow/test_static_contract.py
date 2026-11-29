from __future__ import annotations

import ast
from pathlib import Path

import pytest

from app.services.upbit_squeeze_shadow import writer

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[3]


def test_writer_uses_conflict_do_nothing_for_bars_and_outcomes() -> None:
    assert "ON CONFLICT (market, bar_open_at) DO NOTHING" in writer.INSERT_BAR_SQL
    assert "ON CONFLICT (market, bar_open_at) DO NOTHING" in writer.INSERT_OUTCOME_SQL
    assert "first_received_at" in writer.INSERT_BAR_SQL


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
    assert "BEFORE UPDATE OR DELETE" in migration
    assert "BEFORE TRUNCATE" in migration
    assert "GRANT SELECT, INSERT" in migration
    assert "cannot drop Upbit squeeze forward evidence: rows exist" in migration
    assert "ON CONFLICT" not in migration
