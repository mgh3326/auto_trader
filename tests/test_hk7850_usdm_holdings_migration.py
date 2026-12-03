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


def _render_hk7786_create_table_ddl() -> str:
    """Render hk 7786's op.create_table the way production alembic does.

    Production upgrades run with ``target_metadata=Base.metadata`` in the
    migration context (``alembic/env.py``), whose ``ck`` naming convention
    the transient metadata behind ``op.create_table`` inherits. Offline
    rendering with those same opts reproduces the on-disk names without a
    database.
    """
    from io import StringIO

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    from app.models.base import Base

    migration = _load(VERSIONS / "20261201_hk7786_scoring_holdings.py", "hk7786_render")
    output = StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql",
        opts={
            "as_sql": True,
            "output_buffer": output,
            "target_metadata": Base.metadata,
        },
    )
    migration.op = Operations(context)
    migration.upgrade()
    return output.getvalue()


def test_predecessor_on_disk_name_is_not_the_bare_check_name() -> None:
    """Why the hk 7850 DROP missed: the on-disk name is doubled/truncated.

    hk 7786 passed the full ``ck_...`` name to ``op.create_table`` while the
    repo ``ck`` naming convention (``ck_%(table_name)s_%(constraint_name)s``)
    was active, so production stored the CHECK under a truncated doubled
    name. hk 7850's hard-coded ``DROP CONSTRAINT IF EXISTS <bare name>``
    matched nothing and ``IF EXISTS`` stayed silent, leaving both CHECKs.
    This test would have caught it: it fails if anyone assumes the bare
    name is the on-disk name again. Later widenings must locate the old
    CHECK by definition (``pg_get_constraintdef``), as hk 7868 does.
    """
    import re

    names = re.findall(r"CONSTRAINT (\S+)", _render_hk7786_create_table_ddl())
    assert CHECK not in names
    doubled = [n for n in names if n.startswith("ck_candidate_scoring_holdings_ck_")]
    assert len(doubled) == 1, names


def test_upgrade_drop_references_only_the_bare_name() -> None:
    """Pin the miss: hk 7850 drops exactly one hard-coded name.

    Combined with the test above (the on-disk name is NOT that bare name),
    this documents that the hk 7850 upgrade left the stale CHECK behind on
    every database built through the production migration path. Frozen
    behavior — do not "fix" by editing the shipped migration.
    """
    statements = _run(_load(MIGRATION_PATH, "hk7850_migration"), "upgrade")
    dropped = [s for s in statements if " DROP CONSTRAINT " in s]
    assert len(dropped) == 1
    assert CHECK in dropped[0]
