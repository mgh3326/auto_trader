"""hk 8667: drop the unused news_articles keywords GIN and url btree indexes."""

from __future__ import annotations

import ast
import importlib.util
import io
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.models.news import NewsArticle

_VERSIONS = Path(__file__).resolve().parent.parent / "alembic" / "versions"
_PATH = _VERSIONS / "20261211_hk8667_news_idx_drop.py"
_SPEC = importlib.util.spec_from_file_location("hk8667_news_idx_drop", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
MIGRATION = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(MIGRATION)


def _sql(fn_name: str) -> str:
    output = io.StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql",
        opts={"as_sql": True, "output_buffer": output},
    )
    original_op = MIGRATION.op
    MIGRATION.op = Operations(context)
    try:
        getattr(MIGRATION, fn_name)()
    finally:
        MIGRATION.op = original_op
    return output.getvalue()


def test_migration_runs_in_an_autocommit_block() -> None:
    source = _PATH.read_text(encoding="utf-8")
    assert source.count("autocommit_block()") == 2


def test_upgrade_drops_both_indexes_concurrently_if_exists() -> None:
    sql = _sql("upgrade")
    assert "SET lock_timeout = '5s'" in sql
    assert "DROP INDEX CONCURRENTLY IF EXISTS public.ix_news_articles_keywords" in sql
    assert "DROP INDEX CONCURRENTLY IF EXISTS public.ix_news_articles_url" in sql
    assert "RESET lock_timeout" in sql
    # Only the two redundant indexes: the unique url constraint and the
    # C-collation range index must survive.
    assert "uq_news_article_url" not in sql
    assert "ix_news_articles_url_c" not in sql


def test_downgrade_recreates_both_indexes_concurrently_with_source_definitions() -> (
    None
):
    sql = _sql("downgrade")
    assert "SET lock_timeout = '5s'" in sql
    assert (
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_news_articles_url "
        "ON public.news_articles USING btree (url)"
    ) in sql
    assert (
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_news_articles_keywords "
        "ON public.news_articles USING gin (keywords)"
    ) in sql
    assert "RESET lock_timeout" in sql


def test_single_head_chain_follows_hk8664() -> None:
    revisions: dict[str, set[str]] = {}
    for path in _VERSIONS.glob("*.py"):
        values: dict[str, list[str]] = {}
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            target = value = None
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                target, value = node.target.id, node.value
            elif (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
            ):
                target, value = node.targets[0].id, node.value
            if target in {"revision", "down_revision"} and value is not None:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    values[target] = [value.value]
                elif isinstance(value, ast.Tuple | ast.List):
                    values[target] = [
                        e.value for e in value.elts if isinstance(e, ast.Constant)
                    ]
        if "revision" in values:
            revisions[values["revision"][0]] = set(values.get("down_revision", []))
    parents = set().union(*revisions.values())
    # Later migrations may sit on top of this one; it must stay a single chain.
    heads = [r for r in revisions if r not in parents]
    assert len(heads) == 1
    assert MIGRATION.revision in revisions
    assert revisions[MIGRATION.revision] == {"20261211_hk8664_news_url_c"}


def test_orm_metadata_no_longer_declares_the_dropped_indexes() -> None:
    names = {index.name for index in NewsArticle.__table__.indexes}
    assert "ix_news_articles_keywords" not in names
    assert "ix_news_articles_url" not in names
    assert "ix_news_articles_url_c" in names
    constraints = {c.name for c in NewsArticle.__table__.constraints}
    assert "uq_news_article_url" in constraints
