"""Static shape test for the hk 7441 migration (no DB)."""

from __future__ import annotations

import importlib.util
import inspect
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def _load():
    path = ROOT / "alembic" / "versions" / "20261201_hk7441_pilot_safety.py"
    spec = importlib.util.spec_from_file_location("m7441", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_revision_chain_and_length():
    module = _load()
    assert len(module.revision) <= 32
    assert module.down_revision is not None


def test_append_only_triggers_and_closed_kinds():
    source = inspect.getsource(_load().upgrade)
    assert "'global_kill', 'operator_resume'" in source
    assert "BEFORE UPDATE OR DELETE" in source
    assert "BEFORE TRUNCATE" in source
    assert "reject_mutation" in source
    assert "GRANT SELECT, INSERT" in source


def test_downgrade_refuses_rows():
    source = inspect.getsource(_load().downgrade)
    assert "LOCK TABLE review.pilot_global_kill_events" in source
    assert "RAISE EXCEPTION" in source
