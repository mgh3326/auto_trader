"""hk 6105: TimescaleDB hypertables, continuous aggregates and policy jobs, read-only.

Feeds the `at-schema-doc-timescaledb` artifact of .github/workflows/schema-doc.yml:
README.md (tables) and schema.json (rows).

Usage. The DSN comes from the environment variable SCHEMA_DOC_DSN, never from argv:

    SCHEMA_DOC_DSN=postgresql://... python scripts/ci/timescaledb_policies.py --out DIR

The catalog reads run in one read-only transaction and nothing is written to the database.
The output is sorted and has no internal ids, so the same database gives the same bytes.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

DSN_ENV = "SCHEMA_DOC_DSN"

HYPERTABLES_SQL = r"""
SELECT hypertable_schema, hypertable_name, num_dimensions
FROM timescaledb_information.hypertables
WHERE hypertable_schema NOT LIKE '\_timescaledb%'
"""

CONTINUOUS_AGGREGATES_SQL = """
SELECT view_schema, view_name, hypertable_schema, hypertable_name, materialized_only
FROM timescaledb_information.continuous_aggregates
"""

# Every job that has a hypertable: retention, compression (columnstore) and
# continuous-aggregate refresh policies, plus any user job on a hypertable.
JOBS_SQL = """
SELECT hypertable_schema, hypertable_name, proc_name,
       schedule_interval::text AS schedule_interval, config
FROM timescaledb_information.jobs
WHERE hypertable_schema IS NOT NULL
"""

KIND_ORDER = {"hypertable": 0, "continuous_aggregate": 1, "job": 2}


def clean_config(value: Any) -> Any:
    """Drop internal ids (hypertable_id, mat_hypertable_id, id, any *_id key), recursively."""
    if isinstance(value, dict):
        return {
            key: clean_config(item)
            for key, item in value.items()
            if not (key == "id" or key.endswith("_id"))
        }
    if isinstance(value, list):
        return [clean_config(item) for item in value]
    return value


def build_rows(
    hypertables: list[dict[str, Any]],
    aggregates: list[dict[str, Any]],
    jobs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """One row per object, sorted, so the same catalog always gives the same rows."""
    rows: list[dict[str, Any]] = []
    for row in hypertables:
        rows.append(
            {
                "kind": "hypertable",
                "schema": row["hypertable_schema"],
                "table": row["hypertable_name"],
                "num_dimensions": int(row["num_dimensions"]),
            }
        )
    for row in aggregates:
        rows.append(
            {
                "kind": "continuous_aggregate",
                "schema": row["view_schema"],
                "view": row["view_name"],
                "source_schema": row["hypertable_schema"],
                "source_table": row["hypertable_name"],
                "materialized_only": bool(row["materialized_only"]),
            }
        )
    for row in jobs:
        config = row["config"]
        if isinstance(config, str):
            config = json.loads(config)
        rows.append(
            {
                "kind": "job",
                "job": row["proc_name"],
                "schema": row["hypertable_schema"],
                "table": row["hypertable_name"],
                "schedule_interval": row["schedule_interval"],
                "config": clean_config(config or {}),
            }
        )
    return sorted(
        rows,
        key=lambda r: (KIND_ORDER[r["kind"]], json.dumps(r, sort_keys=True)),
    )


def _cell(value: Any) -> str:
    return str(value).replace("|", "\\|")


def _table(headers: list[str], body: list[list[Any]]) -> list[str]:
    if not body:
        return ["_none_", ""]
    lines = [
        "| " + " | ".join(headers) + " |",
        "|" + "|".join("---" for _ in headers) + "|",
    ]
    lines += ["| " + " | ".join(_cell(v) for v in line) + " |" for line in body]
    return [*lines, ""]


def render_readme(rows: list[dict[str, Any]]) -> str:
    hypertables = [r for r in rows if r["kind"] == "hypertable"]
    aggregates = [r for r in rows if r["kind"] == "continuous_aggregate"]
    jobs = [r for r in rows if r["kind"] == "job"]
    lines = [
        "# TimescaleDB objects and policies",
        "",
        "Read from the CI database after `alembic upgrade head` (hk 6105). Generated; do not edit.",
        "",
        "## Hypertables",
        "",
        *_table(
            ["schema", "table", "dimensions"],
            [[r["schema"], r["table"], r["num_dimensions"]] for r in hypertables],
        ),
        "## Continuous aggregates",
        "",
        *_table(
            ["schema", "view", "source", "materialized only"],
            [
                [
                    r["schema"],
                    r["view"],
                    f"{r['source_schema']}.{r['source_table']}",
                    r["materialized_only"],
                ]
                for r in aggregates
            ],
        ),
        "## Policy jobs",
        "",
        *_table(
            ["job", "schema", "table", "schedule", "config"],
            [
                [
                    r["job"],
                    r["schema"],
                    r["table"],
                    r["schedule_interval"],
                    "`"
                    + json.dumps(r["config"], sort_keys=True, separators=(",", ":"))
                    + "`",
                ]
                for r in jobs
            ],
        ),
    ]
    return "\n".join(lines).rstrip("\n") + "\n"


def write_outputs(out_dir: Path, rows: list[dict[str, Any]]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "README.md").write_text(render_readme(rows), encoding="utf-8")
    (out_dir / "schema.json").write_text(
        json.dumps(rows, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


async def fetch_catalog(
    dsn: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    import asyncpg  # a main dependency; imported here so the formatting tests need no database

    conn = await asyncpg.connect(dsn)
    try:
        async with conn.transaction(readonly=True):
            hypertables = [dict(r) for r in await conn.fetch(HYPERTABLES_SQL)]
            aggregates = [dict(r) for r in await conn.fetch(CONTINUOUS_AGGREGATES_SQL)]
            jobs = [dict(r) for r in await conn.fetch(JOBS_SQL)]
    finally:
        await conn.close()
    return hypertables, aggregates, jobs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", required=True, type=Path, help="output folder")
    args = parser.parse_args(argv)

    dsn = os.environ.get(DSN_ENV, "")
    if not dsn:
        print(f"{DSN_ENV} is not set", file=sys.stderr)
        return 2

    hypertables, aggregates, jobs = asyncio.run(fetch_catalog(dsn))
    rows = build_rows(hypertables, aggregates, jobs)
    write_outputs(args.out, rows)
    print(
        f"timescaledb: {len(hypertables)} hypertables, "
        f"{len(aggregates)} continuous aggregates, {len(jobs)} jobs"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
