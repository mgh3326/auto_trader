"""hk 8730: migration SQL and ORM models describe the same five tables."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

from app.models.financial_data import (
    AnalystReport,
    CollectionObservation,
    ConsensusEstimate,
    FinancialStatementConfirmation,
    FinancialStatementValue,
)

pytestmark = pytest.mark.unit

MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "alembic"
    / "versions"
    / "20261211_hk8730_financial_data.py"
)
MODELS = (
    FinancialStatementValue,
    FinancialStatementConfirmation,
    ConsensusEstimate,
    CollectionObservation,
    AnalystReport,
)


def _load():
    spec = importlib.util.spec_from_file_location("hk8730_migration", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _run(fn) -> list[str]:
    module = _load()
    statements: list[str] = []
    original = module.op.execute
    module.op.execute = lambda sql, *a, **k: statements.append(str(sql))
    try:
        getattr(module, fn)()
    finally:
        module.op.execute = original
    return statements


def test_chained_after_the_current_head_and_marked_additive() -> None:
    module = _load()
    assert module.down_revision == "20261211_hk8731_benchmarks"
    assert len(module.revision) <= 32  # alembic_version.version_num is VARCHAR(32)
    text = MIGRATION.read_text()
    assert text.count("# expand-contract: contract-step 8730") >= len(MODELS)
    assert "DROP TABLE public.fnguide" not in text


def test_every_model_column_and_constraint_is_in_the_create_table_sql() -> None:
    sql = "\n".join(_run("upgrade"))
    for model in MODELS:
        table = model.__tablename__
        match = re.search(
            rf"CREATE TABLE public\.{table} \((.*?)\n        \)\n", sql, re.S
        )
        assert match, table
        body = match.group(1)
        for column in model.__table__.columns:
            assert re.search(rf"\b{column.name}\b", body), (table, column.name)
        for constraint in model.__table__.constraints:
            # Primary keys and foreign keys are unnamed in the DDL (PostgreSQL names
            # them); the foreign keys are asserted by their REFERENCES clause below.
            if constraint.name and not constraint.name.startswith(("pk_", "fk_")):
                # The metadata naming convention prefixes check names once more.
                name = constraint.name.removeprefix(f"ck_{table}_")
                assert name in body, (table, constraint.name)


def test_every_table_is_append_only_and_granted_conditionally() -> None:
    sql = "\n".join(_run("upgrade"))
    for model in MODELS:
        table = model.__tablename__
        assert (
            f"CREATE TRIGGER {table}_append_only\n            BEFORE UPDATE OR DELETE OR TRUNCATE"
            f" ON public.{table}" in sql
        )
        assert f"GRANT SELECT, INSERT ON public.{table} TO at_app" in sql
        assert f"GRANT SELECT ON public.{table} TO at_factortrail_reader" in sql
        assert f"public.{table}_id_seq TO at_app" in sql
    assert "IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app')" in sql
    assert "UPDATE ON" not in sql.replace("BEFORE UPDATE OR DELETE", "")


def test_downgrade_refuses_while_any_table_holds_rows() -> None:
    sql = "\n".join(_run("downgrade"))
    for model in MODELS:
        assert f"EXISTS (SELECT 1 FROM public.{model.__tablename__})" in sql
        assert f"LOCK TABLE public.{model.__tablename__}" in sql
    assert "RAISE EXCEPTION" in sql


def test_a_confirmation_names_one_observation_and_one_immutable_revision() -> None:
    sql = "\n".join(_run("upgrade"))
    body = re.search(
        r"CREATE TABLE public\.financial_statement_confirmations \((.*?)\n        \)\n",
        sql,
        re.S,
    )
    assert body
    text = body.group(1)
    assert "REFERENCES public.collection_observations (id)" in text
    assert "REFERENCES public.financial_statement_values (id)" in text
    assert "UNIQUE (observation_id, value_id)" in text
    # The commit proof of a backfilled cell is on the confirmation; a live one has none.
    assert "legacy_cell_proven boolean," in text
    assert "ix_financial_statement_confirmations_value" in sql


def test_commit_evidence_lives_on_the_observation_and_the_confirmation() -> None:
    sql = "\n".join(_run("upgrade"))
    observations = re.search(
        r"CREATE TABLE public\.collection_observations \((.*?)\n        \)\n", sql, re.S
    )
    values = re.search(
        r"CREATE TABLE public\.financial_statement_values \((.*?)\n        \)\n",
        sql,
        re.S,
    )
    assert observations and values
    assert "source_snapshot_id bigint" in observations.group(1)
    assert "source_committed_at timestamptz" in observations.group(1)
    assert "source_committed_at" not in values.group(1)


def test_downgrade_drops_the_confirmations_before_the_tables_they_reference() -> None:
    drops = [s for s in _run("downgrade") if s.startswith("DROP TABLE")]
    names = [s.rsplit(".", 1)[1] for s in drops]
    assert names.index("financial_statement_confirmations") < names.index(
        "financial_statement_values"
    )
    assert names.index("financial_statement_confirmations") < names.index(
        "collection_observations"
    )


def test_the_guard_ddl_covers_every_financial_data_table() -> None:
    """The bootstrap installs the triggers from this DDL; none may be left out."""
    sql = "\n".join(_run("upgrade"))
    guarded = sorted(
        match[1]
        for match in re.finditer(r"CREATE TRIGGER \w+\s+.*?ON public\.(\w+)", sql, re.S)
    )
    assert guarded == sorted(model.__tablename__ for model in MODELS)
