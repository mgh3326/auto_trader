"""hk 7902 — market scope marker of an execution-ledger reconcile run (no DB)."""

from __future__ import annotations

import sqlite3

import pytest
from sqlalchemy import Column, MetaData, String, Table, select
from sqlalchemy.dialects import postgresql, sqlite

from app.services.execution_ledger.run_scope import (
    build_notes,
    covers_market_clause,
    format_scope,
    normalize_markets,
    parse_scope,
    run_covers_market,
)


def test_normalize_markets_dedupes_and_orders() -> None:
    assert normalize_markets(["us", "kr", "us"]) == ("kr", "us")
    assert normalize_markets([" KR "]) == ("kr",)


@pytest.mark.parametrize("bad", [[], [""], ["crypto"], ["kr", "jp"]])
def test_normalize_markets_rejects_unknown_or_empty(bad: list[str]) -> None:
    with pytest.raises(ValueError):
        normalize_markets(bad)


def test_notes_record_scope_and_keep_the_dry_run_marker() -> None:
    assert build_notes(("kr",), dry_run=False) == "markets=kr"
    assert build_notes(("kr", "us"), dry_run=False) == "markets=kr,us"
    assert build_notes(("us",), dry_run=True) == "commit disabled; markets=us"
    assert format_scope(("kr", "us")) == "markets=kr,us"


@pytest.mark.parametrize(
    ("notes", "kr", "us"),
    [
        ("markets=kr", True, False),
        ("markets=us", False, True),
        ("markets=kr,us", True, True),
        ("commit disabled; markets=us", False, True),
        # legacy rows (no marker) covered both KIS markets
        (None, True, True),
        ("commit disabled", True, True),
        ("", True, True),
    ],
)
def test_parse_scope_and_legacy_rows(notes: str | None, kr: bool, us: bool) -> None:
    assert run_covers_market(notes, "kr") is kr
    assert run_covers_market(notes, "us") is us
    assert (parse_scope(notes) >= {"kr"}) is kr


def test_sql_clause_agrees_with_python_twin() -> None:
    """The SQL twin selects exactly the rows ``run_covers_market`` accepts."""
    table = Table("runs", MetaData(), Column("notes", String, nullable=True))
    notes_values = [
        None,
        "",
        "commit disabled",
        "markets=kr",
        "markets=us",
        "markets=kr,us",
        "markets=kr; account_mode=mock",
        "commit disabled; markets=kr",
        "commit disabled; markets=us",
        "commit disabled; markets=kr,us",
    ]
    assert not run_covers_market("markets=kr; account_mode=mock", "kr")
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE runs (notes TEXT)")
    conn.executemany("INSERT INTO runs VALUES (?)", [(v,) for v in notes_values])
    for market in ("kr", "us"):
        stmt = select(table.c.notes).where(covers_market_clause(table.c.notes, market))
        compiled = stmt.compile(
            dialect=sqlite.dialect(), compile_kwargs={"literal_binds": True}
        )
        got = [row[0] for row in conn.execute(str(compiled))]
        want = [v for v in notes_values if run_covers_market(v, market)]
        assert sorted(got, key=lambda v: v or "") == sorted(want, key=lambda v: v or "")


def test_clause_rejects_other_markets_and_compiles_on_postgres() -> None:
    table = Table("runs", MetaData(), Column("notes", String, nullable=True))
    with pytest.raises(ValueError):
        covers_market_clause(table.c.notes, "crypto")
    sql = str(
        select(table.c.notes)
        .where(covers_market_clause(table.c.notes, "us"))
        .compile(dialect=postgresql.dialect())
    )
    assert "LIKE" in sql
