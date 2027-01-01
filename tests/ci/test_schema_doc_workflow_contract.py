"""hk 6105: the schema-doc workflow is push-to-main and dispatch only, on hosted Linux, with no secrets.

The tests read .github/workflows/schema-doc.yml, so they pin what the workflow does, not how
the YAML is spelled. Note that PyYAML reads the bare key `on` as the boolean True.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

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
