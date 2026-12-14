"""Export the stored market-data PostgreSQL column and key contract without a database."""

import json
import re
from io import StringIO
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import ForeignKeyConstraint, PrimaryKeyConstraint, UniqueConstraint
from sqlalchemy.dialects import postgresql

from app.models.crypto_candles import CryptoCandle1d, CryptoCandle1m
from app.models.market_events import MarketEvent

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT = ROOT / "contracts/market-data/v1/tables.json"
WRITER_REVISION = "20261130_hk7488_mdata_writer"
AUCTION_REVISION = "20261130_hk7543_auction_obs"
AUCTION_TABLE = "research.kr_auction_observations"
MARKET_EVENTS_TABLE = "public.market_events"
PUBLIC_MINUTES_REVISION = "20261211_hk8715_public_minutes"
# hk 8716 moved the research tables below to public and left a same-name compat
# view behind, so the snapshot keeps naming them as research.<table>. The
# snapshot regeneration under public names needs the Fillwire writer to switch
# first and stays a separate change.
RESEARCH_PUBLIC_REVISION = "20261213_hk8716_research_public"
REVIEWED_HEAD = RESEARCH_PUBLIC_REVISION

# These migrations contain the raw SQL definitions and column changes. Crypto
# uses its final ORM shape after the original daily-table rewrite.
DDL_REVISIONS = (
    "87541fdbc954",
    "e7a5b7c9d1f2",
    "bad6e17e4115",
    "142b01f2eba0",
    "20260803_research_kr_candles",
    "20260804_toss_phase2",
    "20261124_hk6145_session_minutes",
    "20261124_hk6148_futures_min",
    "20261125_hk6322_us_toss_venue",
    "20261126_hk6757_auction",
    "20261129_hk7095_daily_rcpt",
    AUCTION_REVISION,
    PUBLIC_MINUTES_REVISION,
)

CREATE = re.compile(
    r"CREATE TABLE (?:IF NOT EXISTS )?([\w.]+)\s*\(\n(.*?)^\s*\);",
    re.MULTILINE | re.DOTALL,
)
ALTER = re.compile(
    r"ALTER TABLE (?:IF EXISTS )?([\w.]+)\s+"
    r"(ADD COLUMN (?:IF NOT EXISTS )?|ALTER COLUMN )(\w+) ([^;\n$]+)"
)
COLUMN = re.compile(r"(\w+) ([\w]+(?:\(\d+,\s*\d+\))?)(.*)")
KEY = re.compile(r"(PRIMARY KEY|UNIQUE)\s*\(([^)]+)\)")
TYPE_NAMES = {"timestamptz": "timestamp with time zone", "bigserial": "bigint"}


def offline_sql(module):
    output = StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": output}
    )
    with Operations.context(context):
        module.upgrade()
    return output.getvalue()


def column_spec(sql_type, nullable):
    sql_type = sql_type.lower()
    return {"type": TYPE_NAMES.get(sql_type, sql_type), "nullable": nullable}


def table_spec(body):
    # The migration DDL starts each column/table constraint on its own line at
    # the same indentation. Continuation lines belong to the preceding item.
    indent = re.match(r"[ \t]*", body).group()
    items = re.split(rf",\n{indent}(?=\w)", body)
    columns, keys = {}, []
    for item in items:
        item = item.strip()
        if item.startswith("CONSTRAINT "):
            item = item.split(maxsplit=2)[2]
        key = KEY.match(item)
        if key:
            keys.append(
                {
                    "kind": key[1].lower().replace(" ", "_"),
                    "columns": key[2].split(", "),
                }
            )
        elif not item.startswith(("CHECK ", "FOREIGN KEY ")):
            column = COLUMN.fullmatch(item)
            if column is None:
                raise ValueError(repr(item))
            name, sql_type, modifiers = column.groups()
            primary = modifiers.startswith(" PRIMARY KEY")
            columns[name] = column_spec(
                sql_type, not primary and not modifiers.startswith(" NOT NULL")
            )
            if primary:
                keys.append({"kind": "primary_key", "columns": [name]})
    return {"columns": columns, "keys": keys}


def apply_ddl(tables, sql, chart_tables):
    for match in CREATE.finditer(sql):
        if match[1] in chart_tables:
            tables[match[1]] = table_spec(match[2])
    for match in ALTER.finditer(sql):
        table, action, column, expression = match.groups()
        # Crypto daily is read from the final ORM, including first_received_at.
        if table not in chart_tables or table == "public.crypto_candles_1d":
            continue
        columns = tables[table]["columns"]
        if action.startswith("ADD COLUMN"):
            columns[column] = column_spec(
                expression.split()[0], "NOT NULL" not in expression
            )
        elif expression.strip() in {"DROP NOT NULL", "SET NOT NULL"}:
            columns[column]["nullable"] = expression.strip() == "DROP NOT NULL"
        elif not expression.startswith("SET DEFAULT "):
            raise ValueError(f"Unsupported chart column DDL: {match[0]}")


def build_snapshot():
    revisions = ScriptDirectory(str(ROOT / "alembic"))
    writer = revisions.get_revision(WRITER_REVISION).module
    # New migrations touching chart DDL must be brought into this projection.
    # Limit inspection to post-baseline revisions, so data-only changes in
    # historical migrations do not become snapshot inputs.
    market_data_tables = (*writer.CHART_TABLES, AUCTION_TABLE, MARKET_EVENTS_TABLE)
    known_names = "|".join(re.escape(name.split(".")[1]) for name in market_data_tables)
    chart_name = rf"(?:public\.|research\.)?(?:{known_names}|\w+_candles_\w+)\b"
    structural_ddl = re.compile(
        rf"(?:CREATE|ALTER|DROP)\s+TABLE\s+(?:IF (?:NOT )?EXISTS\s+)?{chart_name}"
        rf"|\.(?:create_table|drop_table|rename_table|add_column|drop_column|alter_column)"
        rf'\(\s*["\']{chart_name}',
        flags=re.IGNORECASE,
    )
    for step in revisions.iterate_revisions("heads", REVIEWED_HEAD):
        if structural_ddl.search(Path(step.path).read_text(encoding="utf-8")):
            raise ValueError(f"Review chart schema DDL in migration {step.revision}")
    tables = {}
    for revision in DDL_REVISIONS:
        sql = offline_sql(revisions.get_revision(revision).module)
        apply_ddl(tables, sql, market_data_tables)

    for model in (CryptoCandle1m, CryptoCandle1d, MarketEvent):
        table = model.__table__
        keys = [
            {
                "kind": "primary_key"
                if isinstance(key, PrimaryKeyConstraint)
                else "unique",
                "columns": list(key.columns.keys()),
            }
            for key in table.constraints
            if isinstance(key, (PrimaryKeyConstraint, UniqueConstraint))
        ]
        keys.extend(
            {
                "kind": "foreign_key",
                "columns": list(key.columns.keys()),
                "references": {
                    "table": f"public.{key.referred_table.name}",
                    "columns": [element.column.name for element in key.elements],
                },
            }
            for key in table.constraints
            if isinstance(key, ForeignKeyConstraint)
        )
        tables[f"public.{table.name}"] = {
            "columns": {
                column.name: column_spec(
                    column.type.compile(dialect=postgresql.dialect()), column.nullable
                )
                for column in table.columns
            },
            "keys": sorted(keys, key=lambda key: (key["kind"], key["columns"])),
        }

    if set(tables) != set(market_data_tables):
        raise ValueError(
            f"Market-data schema mismatch: {set(tables) ^ set(market_data_tables)}"
        )
    return tables


def render_snapshot():
    return json.dumps(build_snapshot(), indent=2, sort_keys=True) + "\n"


if __name__ == "__main__":
    SNAPSHOT.write_text(render_snapshot(), encoding="utf-8")
