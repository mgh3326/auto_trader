"""hk 8411 — the mock strategy journal accepts the KIS mock venue (static)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
MIGRATION = REPO / "alembic" / "versions" / "20261204_hk8411_kis_mock_venue.py"


def _load() -> object:
    spec = importlib.util.spec_from_file_location("hk8411_venue", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.unit
def test_revision_chain() -> None:
    module = _load()
    assert module.revision == "20261204_hk8411_kis_mock_venue"
    assert module.down_revision == "20261204_hk8354_toss_live_intent"
    assert len(module.revision) <= 32


@pytest.mark.unit
def test_the_check_gains_exactly_the_kis_mock_venue() -> None:
    from app.models.mock_strategy import VENUES

    module = _load()
    source = MIGRATION.read_text()
    assert VENUES[-1] == "kis_mock"
    assert module._VENUES == VENUES[:-1]
    assert '(*_VENUES, "kis_mock")' in source
    assert "_replace_venue_check(_VENUES)" in source
    assert "DROP CONSTRAINT" in source and "venue IN (%" in source


@pytest.mark.unit
def test_downgrade_refuses_while_kis_mock_rows_exist() -> None:
    source = MIGRATION.read_text()
    assert "WHERE venue = 'kis_mock'" in source
    assert "downgrade refused" in source


@pytest.mark.unit
def test_every_contract_operation_carries_the_marker() -> None:
    source = MIGRATION.read_text()
    assert source.count("# expand-contract: contract-step 8411") == 3
