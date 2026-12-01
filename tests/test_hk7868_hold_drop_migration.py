"""hk 7868 — drop the stale scoring holdings CHECK by definition (unit).

The DB round trip (real migration chain + binance-usdm insert) lives in
``test_hk7868_holdings_check_fix_db.py`` and runs in CI. These tests pin the
migration's shape without a database, in the style of the hk 7850 file.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

from alembic.config import Config

from alembic import script

REPO = Path(__file__).resolve().parents[1]
VERSIONS = REPO / "alembic" / "versions"
MIGRATION_PATH = VERSIONS / "20261201_hk7868_hold_drop.py"
REVISION = "20261201_hk7868_hold_drop"
PARENT_REVISION = "20261201_hk7850_usdm_hold_val"

WIDENED = "ck_candidate_scoring_holdings_broker_market"
# The stale production name is a truncation artifact; it must never appear
# hard-coded here (the drop is by definition, not by name).
STALE_FRAGMENT = "ck_candidate_scoring_hold_95fa"


class _OpRecorder:
    """Capture the raw SQL a migration revision would execute."""

    def __init__(self) -> None:
        self.statements: list[str] = []

    def execute(self, statement: Any, *args: Any, **kwargs: Any) -> None:
        self.statements.append(str(statement))


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(module, step: str) -> list[str]:
    recorder = _OpRecorder()
    module.op = recorder
    getattr(module, step)()
    return recorder.statements


def test_revision_chains_and_fits_the_version_table() -> None:
    migration = _load(MIGRATION_PATH, "hk7868_migration")
    assert migration.revision == REVISION
    assert migration.down_revision == PARENT_REVISION
    assert len(REVISION) <= 32
    assert len(PARENT_REVISION) <= 32


def test_the_migration_graph_has_exactly_one_head() -> None:
    directory = script.ScriptDirectory.from_config(Config(str(REPO / "alembic.ini")))
    heads = directory.get_heads()
    assert len(heads) == 1, heads
    ancestry = {rev.revision for rev in directory.walk_revisions("base", heads[0])}
    assert {REVISION, PARENT_REVISION} <= ancestry


def test_upgrade_drops_by_definition_and_keeps_the_widened_check() -> None:
    statements = _run(_load(MIGRATION_PATH, "hk7868_migration"), "upgrade")
    assert len(statements) == 1
    (body,) = statements
    # Found by definition, not by a hard-coded stale name.
    assert "pg_get_constraintdef" in body
    assert "binance-usdm" in body
    assert "quote_ident" in body
    assert "DROP CONSTRAINT" in body
    assert "candidate_scoring_holdings" in body
    # The widened vocabulary is kept, explicitly by name.
    assert WIDENED in body
    # The stale truncation artifact is never named in the executed SQL:
    # naming it would re-bake the assumption that broke hk 7850. (The
    # module docstring may document it; the DO block must not.)
    assert STALE_FRAGMENT not in body


def test_downgrade_is_a_documented_no_op() -> None:
    assert _run(_load(MIGRATION_PATH, "hk7868_migration"), "downgrade") == []
    source = MIGRATION_PATH.read_text()
    assert "no-op" in source.lower() or "no_op" in source.lower()
