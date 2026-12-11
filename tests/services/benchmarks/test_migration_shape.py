from io import StringIO

from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory


def test_benchmark_migration_publishes_immutable_runs_and_rows():
    scripts = ScriptDirectory.from_config(Config("alembic.ini"))
    migration = scripts.get_revision("20261211_hk8731_benchmarks")
    assert migration is not None
    output = StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": output}
    )
    with Operations.context(context):
        migration.module.upgrade()
    ddl = output.getvalue()
    assert "CREATE TABLE public.benchmark_runs" in ddl
    assert "CREATE TABLE public.benchmark_rows" in ddl
    assert "PRIMARY KEY (run_id, venue, symbol)" in ddl
    assert "REFERENCES public.benchmark_runs(run_id)" in ddl
    assert "DEFERRABLE INITIALLY DEFERRED" in ddl
    assert "publication_xid = pg_current_xact_id()" in ddl
    for table in ("benchmark_runs", "benchmark_rows"):
        assert f"BEFORE UPDATE OR DELETE ON public.{table}" in ddl
        assert f"BEFORE TRUNCATE ON public.{table}" in ddl
    assert (
        "GRANT SELECT ON public.benchmark_runs, public.benchmark_rows TO at_factortrail_reader"
        in ddl
    )
