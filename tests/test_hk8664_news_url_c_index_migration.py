"""hk 8664: C-collation index serving the Naver URL prefix lookup."""

from __future__ import annotations

import ast
import importlib.util
import io
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.dialects import postgresql

from app.models.news import NewsArticle
from app.services.symbol_news_store import _prefix_upper_bound, url_prefix_condition

_VERSIONS = Path(__file__).resolve().parent.parent / "alembic" / "versions"
_PATH = _VERSIONS / "20261211_hk8664_news_url_c_index.py"
_SPEC = importlib.util.spec_from_file_location("hk8664_news_url_c", _PATH)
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


def test_upgrade_builds_c_collation_index_concurrently() -> None:
    sql = _sql("upgrade")
    assert (
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_news_articles_url_c "
        'ON public.news_articles (url COLLATE "C")'
    ) in sql
    assert "SET lock_timeout = '5s'" in sql
    assert "RESET lock_timeout" in sql


def test_downgrade_drops_index_concurrently() -> None:
    assert "DROP INDEX CONCURRENTLY IF EXISTS public.ix_news_articles_url_c" in _sql(
        "downgrade"
    )


def test_single_head_chain() -> None:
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
    # Later migrations may sit on top of this one (hk 8667), so only require a
    # single head chain and this revision's own parent.
    assert len([r for r in revisions if r not in parents]) == 1
    assert revisions[MIGRATION.revision] == {"20261210_hk8657_news_rxn_purge"}


def test_orm_metadata_declares_the_index() -> None:
    names = {index.name for index in NewsArticle.__table__.indexes}
    assert "ix_news_articles_url_c" in names


def _compiled(prefix: str):
    return url_prefix_condition(prefix).compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": False}
    )


def test_prefix_condition_is_a_c_collation_range_without_like() -> None:
    compiled = _compiled("https://n.news.naver.com/mnews/article/001/0001")
    sql = str(compiled)
    assert "LIKE" not in sql.upper()
    assert sql.count('COLLATE "C"') == 2
    assert ">=" in sql and "<" in sql
    assert sorted(compiled.params.values()) == [
        "https://n.news.naver.com/mnews/article/001/0001",
        "https://n.news.naver.com/mnews/article/001/0002",
    ]


@pytest.mark.parametrize(
    ("prefix", "upper"),
    [
        ("abc", "abd"),
        ("a%_b", "a%_c"),  # wildcards stay literal characters
        ("a\U0010ffff", "b"),
        ("\U0010ffff", None),
        ("a퟿", "a"),  # skips the surrogate block
    ],
)
def test_prefix_upper_bound(prefix: str, upper: str | None) -> None:
    assert _prefix_upper_bound(prefix) == upper


def test_range_is_equivalent_to_startswith_under_codepoint_order() -> None:
    prefixes = ["http://a/%", "http://a/_x", "http://a/b", "é", "a\U0010ffff"]
    urls = [
        "http://a/%",
        "http://a/%zz",
        "http://a/1",
        "http://a/_x",
        "http://a/_xy",
        "http://a/axx",
        "http://a/b",
        "http://a/bb",
        "http://a/c",
        "é",
        "éa",
        "f",
        "a",
        "a\U0010ffff",
        "a\U0010ffffz",
        "b",
    ]
    for prefix in prefixes:
        upper = _prefix_upper_bound(prefix)
        for url in urls:
            # Python str ordering is code point order == C collation on UTF-8.
            in_range = url >= prefix and (upper is None or url < upper)
            assert in_range == url.startswith(prefix), (prefix, url)
