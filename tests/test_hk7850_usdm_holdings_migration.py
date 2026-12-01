"""hk 7850 — broker 'binance-usdm' widening of the scoring holdings CHECK.

The add revision (expand step) must add the CHECK NOT VALID and never
validate it: VALIDATE CONSTRAINT runs in the follow-up revision (contract
step), where it takes SHARE UPDATE EXCLUSIVE instead of holding ACCESS
EXCLUSIVE across the table scan.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

from alembic.config import Config

from alembic import script

REPO = Path(__file__).resolve().parents[1]
VERSIONS = REPO / "alembic" / "versions"
MIGRATION_PATH = VERSIONS / "20261201_hk7850_usdm_holdings.py"
VALIDATE_PATH = VERSIONS / "20261201_hk7850_usdm_hold_val.py"
REVISION = "20261201_hk7850_usdm_holdings"
VALIDATE_REVISION = "20261201_hk7850_usdm_hold_val"
PARENT_REVISION = "20261201_hk7807_intraday_events"

CHECK = "ck_candidate_scoring_holdings_broker_market"


class _OpRecorder:
    """Capture the raw SQL a migration revision would execute."""

    def __init__(self) -> None:
        self.statements: list[str] = []

    def execute(self, statement: object, *args: object, **kwargs: object) -> None:
        self.statements.append(str(statement))


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(module: Any, step: str) -> list[str]:
    recorder = _OpRecorder()
    module.op = recorder
    getattr(module, step)()
    return recorder.statements


def test_revisions_chain_and_fit_the_version_table() -> None:
    migration = _load(MIGRATION_PATH, "hk7850_migration")
    validate = _load(VALIDATE_PATH, "hk7850_migration_validate")
    assert migration.revision == REVISION
    assert migration.down_revision == PARENT_REVISION
    assert validate.revision == VALIDATE_REVISION
    assert validate.down_revision == REVISION
    # alembic_version.version_num is VARCHAR(32) on production databases.
    assert len(REVISION) <= 32
    assert len(VALIDATE_REVISION) <= 32


def test_the_migration_graph_has_exactly_one_head() -> None:
    # Pin the revisions inside the single chain, not "is the head": a later
    # migration must not break this test.
    directory = script.ScriptDirectory.from_config(Config(str(REPO / "alembic.ini")))
    heads = directory.get_heads()
    assert len(heads) == 1, heads
    ancestry = {rev.revision for rev in directory.walk_revisions("base", heads[0])}
    assert {REVISION, VALIDATE_REVISION} <= ancestry


def test_upgrade_adds_the_check_not_valid_and_never_validates() -> None:
    statements = _run(_load(MIGRATION_PATH, "hk7850_migration"), "upgrade")

    added = [statement for statement in statements if " ADD CONSTRAINT " in statement]
    assert len(added) == 1
    assert CHECK in added[0]
    assert "binance-usdm" in added[0]
    assert added[0].rstrip().endswith("NOT VALID")
    # The scan belongs to the follow-up revision, not this lock.
    assert not any("VALIDATE CONSTRAINT" in statement for statement in statements)
    # The drops are unconditional so re-runs after a partial failure replace
    # the constraint instead of failing on a missing name.
    dropped = [
        statement for statement in statements if " DROP CONSTRAINT " in statement
    ]
    assert dropped and all("IF EXISTS" in statement for statement in dropped)


def test_downgrade_refuses_binance_usdm_rows() -> None:
    statements = _run(_load(MIGRATION_PATH, "hk7850_migration"), "downgrade")

    assert any("broker = 'binance-usdm'" in statement for statement in statements)


def test_validate_revision_validates_the_check() -> None:
    statements = _run(_load(VALIDATE_PATH, "hk7850_migration_validate"), "upgrade")

    assert statements == [
        "ALTER TABLE review.candidate_scoring_holdings VALIDATE CONSTRAINT " + CHECK
    ]
    assert _run(_load(VALIDATE_PATH, "hk7850_migration_validate"), "downgrade") == []
