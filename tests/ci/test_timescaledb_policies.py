"""hk 6105: formatting of the TimescaleDB inventory, with fixed rows and no database.

The script reads the catalog in CI; these tests pin what it writes from rows it is given:
sorted, byte-stable for the same rows in any input order, no internal ids, and the
markdown cells escaped.
"""

from __future__ import annotations

import json
import random

import pytest

from scripts.ci import timescaledb_policies as tp

HYPERTABLES = [
    {
        "hypertable_schema": "public",
        "hypertable_name": "kr_candles_1m",
        "num_dimensions": 2,
    },
    {"hypertable_schema": "public", "hypertable_name": "ab_bars", "num_dimensions": 1},
]
AGGREGATES = [
    {
        "view_schema": "public",
        "view_name": "kr_candles_1h",
        "hypertable_schema": "public",
        "hypertable_name": "kr_candles_1m",
        "materialized_only": False,
    }
]
JOBS = [
    {
        "hypertable_schema": "public",
        "hypertable_name": "kr_candles_1m",
        "proc_name": "policy_retention",
        "schedule_interval": "1 day",
        "config": {"hypertable_id": 5, "drop_after": "30 days"},
    },
    {
        "hypertable_schema": "public",
        "hypertable_name": "kr_candles_1h",
        "proc_name": "policy_refresh_continuous_aggregate",
        "schedule_interval": "01:00:00",
        # asyncpg may hand jsonb over as text; the script must accept both.
        "config": json.dumps(
            {
                "start_offset": "7 days",
                "end_offset": "01:00:00",
                "mat_hypertable_id": 7,
                "hypertable_id": 5,
            }
        ),
    },
]


def _bytes(rows: list[dict]) -> tuple[str, str]:
    """README and schema.json text, exactly as write_outputs writes them."""
    readme = tp.render_readme(rows)
    schema_json = json.dumps(rows, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    return readme, schema_json


def test_clean_config_drops_internal_ids_at_every_depth() -> None:
    config = {
        "hypertable_id": 5,
        "mat_hypertable_id": 7,
        "id": 9,
        "drop_after": "30 days",
        "nested": [{"job_id": 3, "keep": True}],
    }

    assert tp.clean_config(config) == {
        "drop_after": "30 days",
        "nested": [{"keep": True}],
    }


def test_build_rows_is_sorted_by_kind_then_content() -> None:
    rows = tp.build_rows(HYPERTABLES, AGGREGATES, JOBS)

    assert [r["kind"] for r in rows] == [
        "hypertable",
        "hypertable",
        "continuous_aggregate",
        "job",
        "job",
    ]
    assert [r["table"] for r in rows[:2]] == ["ab_bars", "kr_candles_1m"]


def test_same_rows_in_any_input_order_give_the_same_bytes() -> None:
    expected = _bytes(tp.build_rows(HYPERTABLES, AGGREGATES, JOBS))
    rng = random.Random(6105)

    for _ in range(20):
        hypertables = HYPERTABLES[:]
        aggregates = AGGREGATES[:]
        jobs = JOBS[:]
        rng.shuffle(hypertables)
        rng.shuffle(aggregates)
        rng.shuffle(jobs)

        assert _bytes(tp.build_rows(hypertables, aggregates, jobs)) == expected


def test_internal_ids_are_absent_from_both_outputs() -> None:
    readme, schema_json = _bytes(tp.build_rows(HYPERTABLES, AGGREGATES, JOBS))

    for text in (readme, schema_json):
        assert "hypertable_id" not in text
        assert "mat_hypertable_id" not in text
        assert "drop_after" in text  # a real setting survives the cleaning


def test_job_config_text_is_parsed_and_cleaned() -> None:
    rows = tp.build_rows(HYPERTABLES, AGGREGATES, JOBS)
    refresh = next(
        r for r in rows if r["kind"] == "job" and r["job"].endswith("aggregate")
    )

    assert refresh["config"] == {"start_offset": "7 days", "end_offset": "01:00:00"}


def test_schema_json_is_a_sorted_row_list() -> None:
    _readme, schema_json = _bytes(tp.build_rows(HYPERTABLES, AGGREGATES, JOBS))
    parsed = json.loads(schema_json)

    assert isinstance(parsed, list)
    assert len(parsed) == 5
    assert all("kind" in row for row in parsed)


def test_readme_escapes_pipes_in_cells() -> None:
    jobs = [
        {
            "hypertable_schema": "public",
            "hypertable_name": "t",
            "proc_name": "user_job|odd",
            "schedule_interval": "1 hour",
            "config": {},
        }
    ]
    readme = tp.render_readme(tp.build_rows([], [], jobs))

    assert "user_job\\|odd" in readme


def test_empty_sections_render_none() -> None:
    readme = tp.render_readme([])

    assert readme.count("_none_") == 3
    assert readme.endswith("\n")


def test_write_outputs_writes_the_two_files(tmp_path) -> None:
    rows = tp.build_rows(HYPERTABLES, AGGREGATES, JOBS)

    tp.write_outputs(tmp_path / "timescaledb", rows)

    assert sorted(p.name for p in (tmp_path / "timescaledb").iterdir()) == [
        "README.md",
        "schema.json",
    ]
    assert json.loads((tmp_path / "timescaledb" / "schema.json").read_text()) == rows


def test_main_refuses_to_run_without_the_dsn(monkeypatch, tmp_path, capsys) -> None:
    monkeypatch.delenv(tp.DSN_ENV, raising=False)

    assert tp.main(["--out", str(tmp_path / "x")]) == 2
    assert "SCHEMA_DOC_DSN is not set" in capsys.readouterr().err
    assert not (tmp_path / "x").exists()


@pytest.mark.parametrize(
    "sql", [tp.HYPERTABLES_SQL, tp.CONTINUOUS_AGGREGATES_SQL, tp.JOBS_SQL]
)
def test_catalog_queries_only_read(sql: str) -> None:
    lowered = sql.lower()

    for word in ("insert", "update", "delete", "create", "drop", "alter", "grant"):
        assert f" {word} " not in f" {lowered} "
