"""hk 6105: the schema-doc workflow is push-to-main and dispatch only, on hosted Linux, with no secrets.

The tests read .github/workflows/schema-doc.yml, so they pin what the workflow does, not how
the YAML is spelled. Note that PyYAML reads the bare key `on` as the boolean True.
"""

from __future__ import annotations

import json
import random
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts.ci import timescaledb_policies as tp

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "schema-doc.yml"
TBLS_CONFIGS = ("public", "review", "research", "paper")
ARTIFACT_RE = re.compile(r"^at-schema-doc-(public|review|research|paper|timescaledb)$")
TBLS_SHA256 = "43c81f408495d9b626d0265a6ebb57c6d1c4a5e072d3eecc3e88825cc6c64e9a"
REQUIRED_PATHS = {
    "alembic/**",
    ".tbls/**",
    "scripts/ci/timescaledb_policies.py",
    ".github/workflows/schema-doc.yml",
}


def _text() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def _code() -> str:
    """The workflow without its comment lines, so a comment cannot satisfy or break a check."""
    return "\n".join(
        line for line in _text().splitlines() if not line.lstrip().startswith("#")
    )


def _doc() -> dict[str, Any]:
    return yaml.safe_load(_text())


def _triggers(doc: dict[str, Any]) -> dict[str, Any]:
    return doc.get("on", doc.get(True)) or {}


def _run_blocks(doc: dict[str, Any]) -> list[str]:
    blocks: list[str] = []
    for job in doc["jobs"].values():
        for step in job.get("steps") or []:
            if "run" in step:
                blocks.append(str(step["run"]))
    return blocks


def _steps(doc: dict[str, Any]) -> list[dict[str, Any]]:
    return [step for job in doc["jobs"].values() for step in job.get("steps") or []]


def test_no_pull_request_trigger() -> None:
    triggers = _triggers(_doc())

    assert "pull_request" not in triggers
    assert "pull_request_target" not in triggers
    assert "pull_request" not in _code()


def test_push_runs_only_on_main_and_dispatch_is_allowed() -> None:
    triggers = _triggers(_doc())

    assert set(triggers) == {"push", "workflow_dispatch"}
    assert triggers["push"]["branches"] == ["main"]


def test_push_paths_are_the_schema_inputs() -> None:
    paths = set(_triggers(_doc())["push"]["paths"])

    assert paths == REQUIRED_PATHS


def test_permissions_are_read_only() -> None:
    assert _doc()["permissions"] == {"contents": "read"}


def test_no_secrets_context_is_used() -> None:
    assert "secrets." not in _code()


def test_every_job_runs_on_ubuntu_latest_and_never_on_the_post_runner() -> None:
    doc = _doc()

    for name, job in doc["jobs"].items():
        assert job["runs-on"] == "ubuntu-latest", name
    assert "AUTO_TRADER_POST_LINUX_RUNNER" not in _code()


def test_concurrency_is_per_ref_and_cancels_in_progress() -> None:
    concurrency = _doc()["concurrency"]

    assert concurrency["group"] == "schema-doc-${{ github.ref }}"
    assert concurrency["cancel-in-progress"] is True


def test_tbls_is_pinned_and_its_checksum_is_checked_before_unpacking() -> None:
    doc = _doc()
    assert doc["env"]["TBLS_SHA256"] == TBLS_SHA256
    assert doc["env"]["TBLS_VERSION"] == "v1.97.0"

    install = next(
        step["run"]
        for step in _steps(doc)
        if "tbls" in str(step.get("name", "")).lower()
        and "run" in step
        and "sha256sum -c" in step["run"]
    )
    assert install.index("sha256sum -c") < install.index("tar -xzf")


def test_service_image_is_the_production_timescaledb_version() -> None:
    service = _doc()["jobs"]["schema-doc"]["services"]["postgres"]

    assert service["image"] == "timescale/timescaledb:2.26.3-pg17"


def test_every_tbls_doc_and_out_call_passes_config() -> None:
    calls = [
        line.strip()
        for block in _run_blocks(_doc())
        for line in block.splitlines()
        # A message that names a command (echo "... tbls doc failed") is not a call.
        if not line.lstrip().startswith("echo ")
        and re.search(r"(?:^|[\s!;&|(])tbls\s+(?:doc|out)\b", line)
    ]

    assert calls, "the workflow should call tbls doc and tbls out"
    for line in calls:
        assert "--config" in line, line


def test_one_tbls_config_per_schema_exists_and_names_only_its_schema() -> None:
    for schema in TBLS_CONFIGS:
        path = REPO_ROOT / ".tbls" / f"{schema}.yml"
        assert path.is_file(), path
        config = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert config["name"] == f"auto_trader {schema}"
        assert "dsn" not in config


def test_artifacts_are_the_five_named_folders() -> None:
    uploads = [
        step["with"]["name"]
        for step in _steps(_doc())
        if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    ]

    assert sorted(uploads) == sorted(
        [f"at-schema-doc-{s}" for s in (*TBLS_CONFIGS, "timescaledb")]
    )
    for name in uploads:
        assert ARTIFACT_RE.match(name), name
    assert "schema-doc" not in uploads
    assert "auto_trader-schema-doc" not in uploads


def test_the_workflow_has_exactly_one_job() -> None:
    assert set(_doc()["jobs"]) == {"schema-doc"}


# --- acceptance 7: the TimescaleDB inventory script, fixed rows, no database ---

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
