"""hk 8411 — the mock strategy journal accepts the KIS mock venue (static)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
EXPAND = REPO / "alembic" / "versions" / "20261204_hk8411_kis_mock_venue.py"
VALIDATE = REPO / "alembic" / "versions" / "20261204_hk8411_kis_mock_venue_val.py"


def _load(path: Path, name: str) -> object:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.unit
def test_revision_chain() -> None:
    expand = _load(EXPAND, "hk8411_venue")
    validate = _load(VALIDATE, "hk8411_venue_val")
    assert expand.revision == "20261204_hk8411_kis_mock_venue"
    assert expand.down_revision == "20261204_hk8354_toss_live_intent"
    assert validate.revision == "20261204_hk8411_venue_val"
    assert validate.down_revision == expand.revision
    assert len(expand.revision) <= 32 and len(validate.revision) <= 32


@pytest.mark.unit
def test_the_check_gains_exactly_the_kis_mock_venue() -> None:
    from app.models.mock_strategy import VENUES

    module = _load(EXPAND, "hk8411_venue_body")
    source = EXPAND.read_text()
    assert VENUES[-1] == "kis_mock"
    assert module._VENUES == VENUES[:-1]
    assert '(*_VENUES, "kis_mock")' in source
    assert "_replace_venue_check" not in source  # one helper, one job
    assert "_drop_venue_check" in source and "_add_venue_check" in source


@pytest.mark.unit
def test_the_venue_check_is_found_by_meaning_not_by_spelling() -> None:
    """PostgreSQL deparses ``venue IN (...)`` as ``venue = ANY (...)``."""
    source = EXPAND.read_text()
    # never matched by the original SQL spelling; only by column + value marker
    assert "LIKE '%venue IN (%'" not in source
    assert "pg_get_constraintdef(oid) LIKE '%venue%'" in source
    assert "pg_get_constraintdef(oid) LIKE '%alpaca_paper%'" in source
    assert "IF cnt <> 1 THEN" in source
    assert "DROP CONSTRAINT %I" in source


@pytest.mark.unit
def test_the_check_is_added_not_valid_and_validated_apart() -> None:
    source = EXPAND.read_text()
    assert "NOT VALID" in source
    validate = VALIDATE.read_text()
    assert "with op.get_context().autocommit_block():" in validate
    assert "VALIDATE CONSTRAINT paper_demo_venue" in validate


@pytest.mark.unit
def test_downgrade_refuses_while_kis_mock_rows_exist() -> None:
    source = EXPAND.read_text()
    assert "WHERE venue = 'kis_mock'" in source
    assert "downgrade refused" in source


@pytest.mark.unit
def test_every_contract_operation_carries_the_marker() -> None:
    assert EXPAND.read_text().count("# expand-contract: contract-step 8411") == 4
    assert VALIDATE.read_text().count("# expand-contract: contract-step 8411") == 1
