"""hk 8717: verify H5 retirement guards and empty-schema downgrade parity."""

from __future__ import annotations

import importlib.util
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

from alembic.migration import MigrationContext
from alembic.operations import Operations

REPO = Path(__file__).resolve().parents[1]
MIGRATION = REPO / "alembic/versions/20261214_hk8717_table_cleanup.py"
H5_MIGRATION = REPO / "alembic/versions/20260928_task847_h5_state.py"
EXPECTED_DROPS = (
    "binance_h5_intents",
    "binance_h5_nav_samples",
    "binance_h5_opportunities",
    "binance_h5_lane_state",
    "binance_h5_signals",
)


def _load():
    spec = importlib.util.spec_from_file_location("hk8717_table_cleanup", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_h5_migration():
    spec = importlib.util.spec_from_file_location("task847_h5_state", H5_MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_revision_chains_from_the_current_head() -> None:
    migration = _load()
    assert migration.revision == "20261214_hk8717_table_cleanup"
    assert migration.down_revision == "20261214_hk8932_zone_ladder"


def test_upgrade_drops_only_h5_tables_in_foreign_key_order() -> None:
    migration = _load()
    calls: list[tuple[str, str]] = []
    migration.op = SimpleNamespace(
        execute=lambda sql: calls.append(("execute", str(sql))),
        drop_table=lambda name, *, schema: calls.append((schema, name)),
    )

    migration.upgrade()

    assert calls[0][0] == "execute"
    assert "state IN ('entry_reserved', 'holding', 'uncertain')" in calls[0][1]
    assert (
        "'reserved', 'sending', 'acknowledged', 'evidenced', 'uncertain'" in calls[0][1]
    )
    assert calls[1:] == [("review", name) for name in EXPECTED_DROPS]


def test_downgrade_recreates_the_previous_empty_schema() -> None:
    rendered: list[str] = []
    for migration, direction in (
        (_load_h5_migration(), "upgrade"),
        (_load(), "downgrade"),
    ):
        output = StringIO()
        context = MigrationContext.configure(
            dialect_name="postgresql",
            opts={"as_sql": True, "output_buffer": output},
        )
        with Operations.context(context):
            getattr(migration, direction)()
        rendered.append(output.getvalue())

    assert rendered[1] == rendered[0]
