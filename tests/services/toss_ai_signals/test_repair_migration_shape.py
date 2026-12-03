"""Shape of the hk 8202 Toss AI repair migration."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[3]
MIGRATION = REPO / "alembic" / "versions" / "20261203_hk8202_toss_ai_repair.py"


def _migration():
    spec = importlib.util.spec_from_file_location("hk8202_migration", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_revision_chain_and_decision_doc() -> None:
    text = MIGRATION.read_text(encoding="utf-8")
    module = _migration()
    assert module.revision == "20261203_hk8202_toss_ai_repair"
    assert module.down_revision == "20261202_hk8063_reduce_intent"
    assert "decision/2026-12-03/at-toss-ai-repair" in text


def test_deletes_only_the_stated_window_and_null_predicate() -> None:
    module = _migration()
    sql = module.REPAIR_SQL
    assert module.MAX_REPAIRED_ROWS == 238
    predicate = module.PREDICATE
    assert "2026-12-03 03:42:28.751763+00" in predicate
    assert "signal_direction IS NULL" in predicate
    assert "base_date IS NULL" in predicate
    assert "ingested_at = " in predicate
    # Every DELETE is scoped by that predicate (directly or via the trace ids).
    deletes = re.findall(r"DELETE FROM public\.(\w+)", sql)
    assert deletes == [module.NEWS, module.SIGNALS]
    assert sql.count(predicate) == 3  # count, news sub-select, signals delete
    assert "TRUNCATE" not in sql
    assert "DROP" not in sql


def test_refuses_when_more_than_238_rows_match_before_changing_anything() -> None:
    sql = _migration().REPAIR_SQL
    refuse = sql.index("> 238")
    assert "RAISE EXCEPTION" in sql[refuse:]
    assert refuse < sql.index("DISABLE TRIGGER")
    assert refuse < sql.index("DELETE FROM")
    assert "n_deleted <> n_signals" in sql


def test_disables_and_re_enables_only_the_insert_only_triggers() -> None:
    module = _migration()
    sql = module.REPAIR_SQL
    for table in (module.SIGNALS, module.NEWS):
        trigger = f"trg_{table}_insert_only"
        assert f"DISABLE TRIGGER {trigger}" in sql
        assert f"ENABLE TRIGGER {trigger}" in sql
    assert sql.count("DISABLE TRIGGER") == 2
    assert sql.count(" ENABLE TRIGGER") == 2
    assert "no_truncate" not in sql
    assert sql.rindex("ENABLE TRIGGER") > sql.rindex("DELETE FROM")
    # One DO block = one atomic statement: a failure leaves the triggers on.
    assert sql.count("DO $$") == 1


def test_downgrade_is_a_no_op() -> None:
    module = _migration()
    assert module.downgrade() is None
    text = MIGRATION.read_text(encoding="utf-8")
    assert "op.execute" not in text.split("def downgrade")[1]
