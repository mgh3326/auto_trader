from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import cast

VERSIONS_DIR = Path("alembic/versions")
SQL_HELPER_PATH = Path("scripts/sql/us_candles_timescale.sql")
BASE_TABLE = "us_candles_1m"
AGGREGATE_VIEWS = [
    "us_candles_5m",
    "us_candles_15m",
    "us_candles_30m",
    "us_candles_1h",
]
ALL_OBJECTS = [BASE_TABLE, *AGGREGATE_VIEWS]


def _read_migration(pattern: str) -> tuple[Path, str]:
    matches = sorted(VERSIONS_DIR.glob(pattern))
    assert matches, f"migration file matching {pattern} is missing"
    path = matches[-1]
    return path, path.read_text(encoding="utf-8")


def _extract_revision(content: str) -> str:
    match = re.search(r'revision: str = "([^"]+)"', content)
    assert match, "revision id is missing"
    return match.group(1)


def _extract_policy_targets(content: str, policy_name: str) -> set[str]:
    pattern = rf"{policy_name}\(\s*'public\.(us_candles_[^']+)'"
    return set(re.findall(pattern, content, flags=re.DOTALL))


def _collect_revision_heads() -> set[str]:
    revisions: set[str] = set()
    referenced: set[str] = set()

    for path in VERSIONS_DIR.glob("*.py"):
        content = path.read_text(encoding="utf-8")
        module = ast.parse(content, filename=path.name)
        assignments: dict[str, object] = {}

        for node in module.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id in {
                        "revision",
                        "down_revision",
                    }:
                        assert node.value is not None
                        assignments[target.id] = ast.literal_eval(node.value)
            elif isinstance(node, ast.AnnAssign):
                if isinstance(node.target, ast.Name) and node.target.id in {
                    "revision",
                    "down_revision",
                }:
                    assert node.value is not None
                    assignments[node.target.id] = ast.literal_eval(node.value)

        assert "revision" in assignments, f"revision id is missing in {path.name}"
        revision = assignments["revision"]
        assert isinstance(revision, str), f"revision must be a string in {path.name}"
        revisions.add(revision)

        assert "down_revision" in assignments, (
            f"down_revision is missing in {path.name}"
        )
        down_revision = assignments["down_revision"]
        if isinstance(down_revision, str):
            referenced.add(down_revision)
        elif down_revision is not None:
            assert isinstance(down_revision, tuple | list), (
                f"down_revision must be str, tuple, list, or None in {path.name}"
            )
            parent_revisions = cast("tuple[object, ...] | list[object]", down_revision)
            for item in parent_revisions:
                assert isinstance(item, str), (
                    f"down_revision entries must be strings in {path.name}"
                )
                referenced.add(item)

    return revisions - referenced


def test_us_candles_migration_chain_continues_existing_candle_branch() -> None:
    _, timescale_content = _read_migration("*_add_us_candles_timescale.py")
    _, retention_content = _read_migration("*_add_us_candles_retention_policy.py")

    assert (
        'down_revision: str | Sequence[str] | None = "d31f0a2b4c6d"'
        in timescale_content
    )
    assert (
        f'down_revision: str | Sequence[str] | None = "{_extract_revision(timescale_content)}"'
        in retention_content
    )


def test_revision_graph_has_single_final_head() -> None:
    heads = _collect_revision_heads()

    # Should have exactly one head (no branch divergence)
    assert len(heads) == 1, f"Expected single head, got: {heads}"


def test_merge_kr_intraday_and_us_candle_heads_migration_structure() -> None:
    _, merge_content = _read_migration("*_merge_kr_intraday_and_us_candle_heads.py")

    # Verify merge migration has correct down_revision pointing to both branches
    assert (
        'down_revision: str | Sequence[str] | None = ("5c6d7e8f9012", "a9d6e4c2b1f0")'
        in merge_content
    )


def test_merge_trade_review_and_rss_news_heads_migration_structure() -> None:
    _, merge_content = _read_migration("*_merge_trade_review_and_rss_news_heads.py")

    assert (
        'down_revision: str | Sequence[str] | None = ("672f39265fed", "f3a4b5c6d7e8")'
        in merge_content
    )


def test_us_candles_timescale_migration_defines_required_base_table_contract() -> None:
    _, content = _read_migration("*_add_us_candles_timescale.py")

    required_fragments = [
        "CREATE TABLE public.us_candles_1m",
        "time TIMESTAMPTZ NOT NULL",
        "symbol TEXT NOT NULL",
        "exchange TEXT NOT NULL",
        "open NUMERIC NOT NULL",
        "high NUMERIC NOT NULL",
        "low NUMERIC NOT NULL",
        "close NUMERIC NOT NULL",
        "volume NUMERIC NOT NULL",
        "value NUMERIC NOT NULL",
        "exchange IN ('NASD', 'NYSE', 'AMEX')",
        "UNIQUE (time, symbol, exchange)",
        "create_hypertable(",
        "'public.us_candles_1m'",
        "(symbol, exchange, time DESC)",
    ]

    for fragment in required_fragments:
        assert fragment in content


def test_us_candle_objects_appear_in_timescale_migration_and_operator_sql() -> None:
    _, migration_content = _read_migration("*_add_us_candles_timescale.py")
    sql_content = SQL_HELPER_PATH.read_text(encoding="utf-8")

    for object_name in ALL_OBJECTS:
        qualified_name = f"public.{object_name}"
        assert qualified_name in migration_content
        assert qualified_name in sql_content


def test_continuous_aggregate_policies_exist_for_all_us_rollups() -> None:
    _, migration_content = _read_migration("*_add_us_candles_timescale.py")
    sql_content = SQL_HELPER_PATH.read_text(encoding="utf-8")

    expected = set(AGGREGATE_VIEWS)
    assert (
        _extract_policy_targets(migration_content, "add_continuous_aggregate_policy")
        == expected
    )
    assert (
        _extract_policy_targets(sql_content, "add_continuous_aggregate_policy")
        == expected
    )


def test_retention_policies_exist_for_us_base_table_and_all_rollups() -> None:
    _, migration_content = _read_migration("*_add_us_candles_retention_policy.py")
    sql_content = SQL_HELPER_PATH.read_text(encoding="utf-8")

    expected = set(ALL_OBJECTS)
    assert (
        _extract_policy_targets(migration_content, "add_retention_policy") == expected
    )
    assert _extract_policy_targets(sql_content, "add_retention_policy") == expected
    assert "90 days" in migration_content
    assert "90 days" in sql_content


def test_timescaledb_version_guard_requires_2_15_or_newer() -> None:
    _, migration_content = _read_migration("*_add_us_candles_timescale.py")
    sql_content = SQL_HELPER_PATH.read_text(encoding="utf-8")

    for content in (migration_content, sql_content):
        assert "timescaledb extension is not installed" in content
        assert "(2, 15, 0)" in content
        assert "2.15.0" in content


def test_us_hourly_cagg_uses_session_aligned_new_york_buckets() -> None:
    _, migration_content = _read_migration("*_add_us_candles_timescale.py")
    sql_content = SQL_HELPER_PATH.read_text(encoding="utf-8")

    required_fragments = [
        "CREATE MATERIALIZED VIEW public.us_candles_1h",
        "timezone => 'America/New_York'",
        "\"offset\" => INTERVAL '30 minutes'",
        "AT TIME ZONE 'America/New_York'",
        "TIME '09:30'",
        "TIME '16:00'",
    ]

    forbidden_fragments = [
        "time_bucket(INTERVAL '1 hour', time, 'Asia/Seoul')",
        "time_bucket(INTERVAL '1 hour', time, 'UTC')",
    ]

    for content in (migration_content, sql_content):
        for fragment in required_fragments:
            assert fragment in content
        for fragment in forbidden_fragments:
            assert fragment not in content


def test_operator_sql_contains_refresh_calls_for_all_aggregate_views() -> None:
    content = SQL_HELPER_PATH.read_text(encoding="utf-8")

    pattern = r"refresh_continuous_aggregate\(\s*'public\.(us_candles_[^']+)'"
    assert set(re.findall(pattern, content, flags=re.DOTALL)) == set(AGGREGATE_VIEWS)
