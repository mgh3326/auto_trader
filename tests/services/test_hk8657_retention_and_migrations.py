"""hk 8657: the three retirements — migration shapes, retention rule, no leftover callers.

No database. A fake connection stands in for PostgreSQL: it answers the few queries each
piece asks and records every statement it is given, so the tests can check the order and
scope of what would run.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import re
from datetime import date, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa

from app.services.krx_short_balance import retention

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
VERSIONS = ROOT / "alembic" / "versions"


def _load(stem: str):
    path = VERSIONS / f"{stem}.py"
    spec = importlib.util.spec_from_file_location(f"mig_{stem}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, path.read_text(encoding="utf-8")


SHORT, SHORT_SRC = _load("20261210_hk8657_short_bal_trim")
TOSS, TOSS_SRC = _load("20261210_hk8657_toss_1m_drop")
NEWS, NEWS_SRC = _load("20261210_hk8657_news_rxn_purge")


# --------------------------------------------------------------------------- fakes
def _tgenabled(text: str, state):
    """asyncpg decodes the internal "char" type of pg_trigger.tgenabled as bytes."""
    if state is None or "tgenabled::text" in text:
        return state
    return state.encode()


class _Result:
    def __init__(self, rows):
        self._rows = list(rows)

    def scalar_one(self):
        return self._rows[0][0] if self._rows else None

    def scalar_one_or_none(self):
        return self._rows[0][0] if self._rows else None

    def all(self):
        return list(self._rows)

    def one(self):
        return self._rows[0]

    def __iter__(self):
        return iter(self._rows)


class FakeConn:
    """Sync stand-in for a migration connection; ``answer`` maps a statement to rows."""

    def __init__(self, answer):
        self.answer = answer
        self.statements: list[str] = []

    def execute(self, statement, params=None):
        text = str(statement)
        self.statements.append(text)
        return _Result(self.answer(text, params or {}))


# ----------------------------------------------------------------- revision chain
def test_the_three_migrations_form_one_chain_on_the_head_they_were_written_on() -> None:
    assert SHORT.down_revision == "20261210_hk8655_momentum_raw"
    assert TOSS.down_revision == SHORT.revision
    assert NEWS.down_revision == TOSS.revision
    for module, stem in (
        (SHORT, "20261210_hk8657_short_bal_trim"),
        (TOSS, "20261210_hk8657_toss_1m_drop"),
        (NEWS, "20261210_hk8657_news_rxn_purge"),
    ):
        assert module.revision == stem
        assert len(module.revision) <= 32  # alembic_version.version_num is varchar(32)
    for mine in (NEWS.revision,):
        successors = [
            p.name
            for p in VERSIONS.glob("*.py")
            if re.search(
                rf"""down_revision[^=]*=\s*["']{mine}["']""", p.read_text("utf-8")
            )
        ]
        # hk 8664 is the one later migration allowed to build on this chain.
        successors = [
            name for name in successors if name != "20261211_hk8664_news_url_c_index.py"
        ]
        assert successors == [], "the chain is no longer a head; re-check its base"


@pytest.mark.parametrize("source", [SHORT_SRC, TOSS_SRC, NEWS_SRC])
def test_each_migration_carries_the_contract_marker(source: str) -> None:
    assert re.search(r"^# expand-contract: contract-step 8657$", source, re.M)


@pytest.mark.parametrize("module", [SHORT, TOSS, NEWS])
def test_downgrade_restores_nothing_and_warns_instead_of_failing(
    module, caplog
) -> None:
    # The real-PostgreSQL chain tests walk every revision down on an empty database, so a
    # refusal would break them. The downgrade must be a loud no-op, not a silent one.
    with caplog.at_level("WARNING", logger="alembic.runtime.migration"):
        module.downgrade()
    assert any("hk 8657 downgrade" in r.getMessage() for r in caplog.records)
    assert "raise" not in module.downgrade.__code__.co_names


def test_toss_cutoff_is_bound_as_a_datetime_not_a_string() -> None:
    # asyncpg rejects a str for a timestamptz parameter (found by the CI chain tests).
    seen: dict = {}

    def answer(text: str, params: dict):
        if "information_schema.columns" in text:
            return [(c,) for c in TOSS._EXPECTED_COLUMNS]
        if "retrieved_at >=" in text:
            seen.update(params)
            return [(0,)]
        return []

    TOSS._check_shape(FakeConn(answer))
    from datetime import datetime

    assert isinstance(seen["cutoff"], datetime) and seen["cutoff"].tzinfo is not None
    assert seen["cutoff"].isoformat() == "2026-10-01T00:00:00+00:00"


@pytest.mark.parametrize("source", [SHORT_SRC, NEWS_SRC])
def test_data_migrations_run_in_autocommit_batches_and_skip_offline_sql(
    source: str,
) -> None:
    assert "autocommit_block()" in source
    assert "if migration.as_sql:" in source
    assert "SET lock_timeout = '5s'" in source


# ------------------------------------------------------------- short balance trim
def test_short_balance_migration_pins_the_service_constants() -> None:
    assert SHORT._KEEP_SESSIONS == retention.KEEP_SESSIONS == 252
    assert SHORT._ROW_GUARD == retention.ROW_GUARD_TRIGGER
    assert SHORT._TABLE == retention.TABLE
    assert SHORT._TRUNCATE_GUARD == "trg_kr_krx_short_balance_daily_no_truncate"
    days = [date(2024, 1, 2), date(2024, 1, 3)]
    assert SHORT._batch_sql(days) == retention.delete_batch_sql(days)


def test_the_batch_is_one_do_block_that_turns_the_row_guard_off_and_on_again() -> None:
    days = [date(2024, 1, 2), date(2024, 1, 3)]
    sql = retention.delete_batch_sql(days)
    assert sql.count("DO $retention$") == 1 and sql.endswith("END $retention$")
    off = sql.index(f"DISABLE TRIGGER {retention.ROW_GUARD_TRIGGER}")
    delete = sql.index("DELETE FROM")
    on = sql.index(f"ENABLE TRIGGER {retention.ROW_GUARD_TRIGGER}")
    assert off < delete < on
    # The scope is exactly the listed whole dates; the TRUNCATE guard is not touched.
    assert "trade_date IN (DATE '2024-01-02', DATE '2024-01-03')" in sql
    assert "no_truncate" not in sql and "TRUNCATE" not in sql
    assert sql.count("DELETE FROM") == 1


def _short_conn(distinct_dates: list[date], *, row_guard="O", truncate_guard="O"):
    def answer(text: str, params: dict):
        if "information_schema.columns" in text:
            return [(c,) for c in SHORT._EXPECTED_COLUMNS]
        if "FROM pg_trigger" in text:
            return [
                (SHORT._ROW_GUARD, _tgenabled(text, row_guard)),
                (SHORT._TRUNCATE_GUARD, _tgenabled(text, truncate_guard)),
            ]
        if "OFFSET" in text:
            ordered = sorted(distinct_dates, reverse=True)
            return (
                [(ordered[params["offset"]],)]
                if len(ordered) > params["offset"]
                else []
            )
        if "SELECT DISTINCT trade_date" in text:
            return [(d,) for d in sorted(distinct_dates) if d < params["cutoff"]]
        return []

    return FakeConn(answer)


def _dates(n: int) -> list[date]:
    start = date(2024, 1, 1)
    return [start + timedelta(days=i) for i in range(n)]


def test_migration_selects_dates_older_than_the_252nd_newest() -> None:
    conn = _short_conn(_dates(300))
    old = SHORT._old_dates(conn)
    ordered = sorted(_dates(300), reverse=True)
    assert old == sorted(ordered[252:])  # the 48 oldest
    assert len(old) == 48


@pytest.mark.parametrize("count", [1, 251, 252])
def test_nothing_is_selected_at_or_below_252_distinct_dates(count: int) -> None:
    assert SHORT._old_dates(_short_conn(_dates(count))) == []


def test_migration_trim_batches_20_dates_and_rechecks_the_guards() -> None:
    state = {"dates": _dates(300)}

    def answer(text: str, params: dict):
        # After the deletes the old dates are gone, as they would be in the table.
        if text.startswith("DO $retention$"):
            doomed = set(re.findall(r"DATE '([\d-]+)'", text))
            state["dates"] = [d for d in state["dates"] if d.isoformat() not in doomed]
            return []
        return _short_conn(state["dates"]).answer(text, params)

    conn = FakeConn(answer)
    SHORT._trim(conn)
    do_blocks = [s for s in conn.statements if s.startswith("DO $retention$")]
    assert len(do_blocks) == 3  # 48 dates, 20 per batch
    assert all(s.count("DATE '") <= 20 for s in do_blocks)
    assert len(state["dates"]) == 252
    assert any("RESET lock_timeout" in s for s in conn.statements)


@pytest.mark.parametrize(
    "kwargs", [{"row_guard": "D"}, {"truncate_guard": "D"}, {"row_guard": None}]
)
def test_migration_refuses_when_a_guard_is_missing_or_disabled(kwargs) -> None:
    conn = _short_conn(_dates(300), **kwargs)
    with pytest.raises(RuntimeError, match="hk 8657 refuses"):
        SHORT._trim(conn)
    assert not any(s.startswith("DO $retention$") for s in conn.statements)


def test_migration_refuses_on_a_missing_column() -> None:
    def answer(text: str, params: dict):
        return [("trade_date",)] if "information_schema.columns" in text else []

    with pytest.raises(RuntimeError, match="missing columns"):
        SHORT._check_shape(FakeConn(answer))


# ---------------------------------------------------------- retention service / CLI
class _AsyncConn:
    """Async stand-in used by the retention service and the CLI."""

    def __init__(self, distinct_dates, rows_per_date=3, guard="O"):
        self.dates = list(distinct_dates)
        self.rows_per_date = rows_per_date
        self.guard = guard
        self.statements: list[str] = []
        self.autocommit = False

    async def execution_options(self, **options):
        self.autocommit = options.get("isolation_level") == "AUTOCOMMIT"
        return self

    async def execute(self, statement, params=None):
        text = str(statement)
        params = params or {}
        self.statements.append(text)
        if "FROM pg_trigger" in text:
            return _Result([(_tgenabled(text, self.guard),)])
        if "OFFSET" in text:
            ordered = sorted(self.dates, reverse=True)
            offset = params["offset"]
            return _Result([(ordered[offset],)] if len(ordered) > offset else [])
        if "GROUP BY trade_date ORDER BY trade_date" in text:
            return _Result(
                [
                    (d, self.rows_per_date)
                    for d in sorted(self.dates)
                    if d < params["cutoff"]
                ]
            )
        if text.startswith("DO $retention$"):
            doomed = set(re.findall(r"DATE '([\d-]+)'", text))
            self.dates = [d for d in self.dates if d.isoformat() not in doomed]
        return _Result([])


def test_plan_selects_exactly_the_rows_older_than_the_252nd_session() -> None:
    conn = _AsyncConn(_dates(300), rows_per_date=3)
    chosen = asyncio.run(retention.plan(conn))
    ordered = sorted(_dates(300), reverse=True)
    assert chosen.cutoff == ordered[251]  # the oldest session that is kept
    assert [d for d, _ in chosen.selected] == sorted(ordered[252:])
    assert chosen.dates == 48 and chosen.rows == 48 * 3
    # The plan only reads.
    assert not any(s.startswith(("DO ", "DELETE", "ALTER")) for s in conn.statements)


@pytest.mark.parametrize("count", [0, 100, 252])
def test_plan_selects_nothing_when_the_window_is_not_exceeded(count: int) -> None:
    chosen = asyncio.run(retention.plan(_AsyncConn(_dates(count))))
    assert chosen.selected == () and chosen.rows == 0
    # Below the window there is no 252nd date; at exactly 252 the oldest is the cutoff.
    assert chosen.cutoff is None if count < 252 else chosen.cutoff == _dates(252)[0]


def test_the_retention_sql_scopes_to_dates_before_the_cutoff() -> None:
    assert "trade_date < :cutoff" in retention._SELECTED_DATES_SQL
    assert "GROUP BY trade_date ORDER BY trade_date DESC OFFSET :offset" in (
        retention._CUTOFF_SQL
    )


def test_prune_deletes_in_batches_and_leaves_exactly_252_dates() -> None:
    conn = _AsyncConn(_dates(300))
    chosen = asyncio.run(retention.plan(conn))
    removed = asyncio.run(retention.prune(conn, chosen, batch_dates=20))
    assert removed == 48 and len(conn.dates) == 252
    assert sorted(conn.dates) == sorted(_dates(300))[48:]
    do_blocks = [s for s in conn.statements if s.startswith("DO $retention$")]
    assert len(do_blocks) == 3


def test_prune_refuses_a_disabled_guard_before_deleting() -> None:
    conn = _AsyncConn(_dates(300), guard="D")
    chosen = asyncio.run(retention.plan(conn))
    with pytest.raises(RuntimeError, match="refusing"):
        asyncio.run(retention.prune(conn, chosen))
    assert not any(s.startswith("DO $retention$") for s in conn.statements)


def _cli(monkeypatch, conn: _AsyncConn):
    import scripts.prune_krx_short_balance as cli

    class _Ctx:
        async def __aenter__(self):
            return conn

        async def __aexit__(self, *_exc):
            return False

    class _Engine:
        def connect(self):
            return _Ctx()

        async def dispose(self):
            return None

    monkeypatch.setattr(cli, "create_async_engine", lambda _url: _Engine())
    monkeypatch.setenv("AT_TEST_DSN", "postgresql+asyncpg://owner@host/db")
    return cli


def test_cli_dry_run_reports_and_never_deletes(monkeypatch, capsys) -> None:
    conn = _AsyncConn(_dates(300))
    cli = _cli(monkeypatch, conn)
    assert cli.main(["--database-url-env", "AT_TEST_DSN"]) == 0
    summary = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert summary["mode"] == "dry-run"
    assert summary["keep_sessions"] == 252
    assert summary["dates_selected"] == 48 and summary["rows_selected"] == 144
    assert summary["oldest_kept_trade_date"] == sorted(_dates(300))[48].isoformat()
    assert "dates_deleted" not in summary
    assert len(conn.dates) == 300
    assert not any(s.startswith(("DO ", "DELETE", "ALTER")) for s in conn.statements)


def test_cli_commit_deletes_through_an_autocommit_connection(
    monkeypatch, capsys
) -> None:
    conn = _AsyncConn(_dates(300))
    cli = _cli(monkeypatch, conn)
    assert cli.main(["--commit", "--database-url-env", "AT_TEST_DSN"]) == 0
    summary = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert summary["mode"] == "commit" and summary["dates_deleted"] == 48
    assert conn.autocommit and len(conn.dates) == 252


def test_cli_requires_the_dsn_variable_and_never_prints_it(monkeypatch, capsys) -> None:
    import scripts.prune_krx_short_balance as cli

    monkeypatch.delenv("AT_MISSING_DSN", raising=False)
    assert cli.main(["--database-url-env", "AT_MISSING_DSN"]) == 2
    assert "AT_MISSING_DSN is not set" in capsys.readouterr().out


def test_dagu_copy_is_unregistered_and_runs_the_commit_cli() -> None:
    import yaml

    path = (
        ROOT
        / "deploy/dagu/at-krx-short-balance-retention/at-krx-short-balance-retention.yaml"
    )
    doc = yaml.safe_load(path.read_text())
    script = doc["steps"][0]["script"]
    assert "scripts.prune_krx_short_balance" in script and "--commit" in script
    header = path.read_text().splitlines()[0]
    assert "Dagu 복사본" in header and "저장소가 등록하지 않는다" in header


# ---------------------------------------------------------------- toss table drop
def test_toss_drop_removes_the_caggs_then_the_table_without_cascade() -> None:
    assert "CASCADE" not in TOSS_SRC.split('"""')[2]  # code, not the docstring
    first_cagg = TOSS_SRC.index("DROP MATERIALIZED VIEW IF EXISTS")
    table = TOSS_SRC.index('f"DROP TABLE research.{_TABLE}"')
    assert first_cagg < table
    assert TOSS._CAGGS == (
        "kr_candles_5m_toss",
        "kr_candles_15m_toss",
        "kr_candles_30m_toss",
        "kr_candles_1h_toss",
    )
    assert TOSS._TABLE == "kr_candles_1m_toss"


def test_toss_drop_names_the_dump_step_and_the_write_cutoff() -> None:
    assert "pg_dump" in TOSS_SRC and "/srv/at/dumps" in TOSS_SRC
    assert TOSS._LAST_WRITE_BEFORE == "2026-10-01 00:00:00+00"


def _toss_conn(*, exists=True, newer=0, columns=None):
    cols = TOSS._EXPECTED_COLUMNS if columns is None else columns

    def answer(text: str, params: dict):
        if "to_regclass" in text:
            return [(exists,)]
        if "information_schema.columns" in text:
            return [(c,) for c in cols]
        if "retrieved_at >=" in text:
            return [(newer,)]
        return []

    return FakeConn(answer)


def test_toss_drop_refuses_rows_written_after_the_cutoff() -> None:
    conn = _toss_conn(newer=1)
    with pytest.raises(RuntimeError, match="writer is still alive"):
        TOSS._check_shape(conn)


def test_toss_drop_refuses_an_unexpected_shape() -> None:
    with pytest.raises(RuntimeError, match="missing columns"):
        TOSS._check_shape(_toss_conn(columns={"time_utc"}))


def test_toss_drop_is_a_noop_when_the_table_is_already_gone(monkeypatch) -> None:
    conn = _toss_conn(exists=False)
    executed: list[str] = []
    monkeypatch.setattr(TOSS.op, "get_bind", lambda: conn)
    monkeypatch.setattr(TOSS.op, "execute", lambda sql: executed.append(str(sql)))
    monkeypatch.setattr(
        TOSS.op, "get_context", lambda: type("C", (), {"as_sql": False})()
    )
    TOSS.upgrade()
    assert executed == []


def test_toss_drop_executes_caggs_then_table_when_the_checks_pass(monkeypatch) -> None:
    conn = _toss_conn()
    executed: list[str] = []
    monkeypatch.setattr(TOSS.op, "get_bind", lambda: conn)
    monkeypatch.setattr(TOSS.op, "execute", lambda sql: executed.append(str(sql)))
    monkeypatch.setattr(
        TOSS.op, "get_context", lambda: type("C", (), {"as_sql": False})()
    )
    TOSS.upgrade()
    assert executed[-1] == "DROP TABLE research.kr_candles_1m_toss"
    assert list(executed[:-1]) == [
        f"DROP MATERIALIZED VIEW IF EXISTS research.{v}" for v in TOSS._CAGGS
    ]


# ---------------------------------------------------------- news_reaction purge
def _news_conn(
    *, revision_guard="O", truncate_guard="O", foreign=0, pointed=0, foreign_in=None
):
    """``foreign`` counts every table; ``foreign_in`` limits it to one table name."""

    def answer(text: str, params: dict):
        if "information_schema.columns" in text:
            table = params["table"]
            return [(c,) for c in NEWS._EXPECTED_COLUMNS[table]]
        if "FROM pg_trigger" in text:
            return [
                (NEWS._REVISION_GUARD, _tgenabled(text, revision_guard)),
                (NEWS._REVISION_TRUNCATE_GUARD, _tgenabled(text, truncate_guard)),
            ]
        if "source IS DISTINCT FROM :source" in text:
            if foreign_in is None or f"public.{foreign_in} " in text:
                return [(foreign,)]
            return [(0,)]
        if "market_event_sources" in text and "count(*)" in text:
            return [(pointed,)]
        if "min(id), max(id)" in text:
            return [(1, 45_000)]
        if "count(*) FROM public." in text:
            return [(0,)]
        return []

    return FakeConn(answer)


def test_news_purge_deletes_revisions_then_values_and_events_then_partitions() -> None:
    conn = _news_conn()
    NEWS._purge(conn)
    deletes = [s for s in conn.statements if "DELETE FROM" in s]
    kinds = []
    for s in deletes:
        for table in (
            "market_event_revisions",
            "market_event_values",
            "market_events",
            "market_event_ingestion_partitions",
        ):
            if f"DELETE FROM public.{table}" in s:
                kinds.append(table)
                break
    first = {k: kinds.index(k) for k in set(kinds)}
    assert (
        first["market_event_revisions"]
        < first["market_event_values"]
        < first["market_events"]
        < first["market_event_ingestion_partitions"]
    )
    # three 20,000-id windows over 1..45,000 for each id-windowed table
    assert kinds.count("market_event_revisions") == 3
    assert kinds.count("market_events") == 3 and kinds.count("market_event_values") == 3
    assert kinds.count("market_event_ingestion_partitions") == 1


def test_news_purge_scope_is_the_category_and_the_guard_is_off_only_in_a_do_block() -> (
    None
):
    conn = _news_conn()
    NEWS._purge(conn)
    for statement in conn.statements:
        if "DELETE FROM" not in statement:
            continue
        assert "news_reaction" in statement or ":category" in statement
    for do_block in (s for s in conn.statements if s.startswith("DO $retention$")):
        assert do_block.count("DO $retention$") == 1
        off = do_block.index(f"DISABLE TRIGGER {NEWS._REVISION_GUARD}")
        delete = do_block.index("DELETE FROM public.market_event_revisions")
        on = do_block.index(f"ENABLE TRIGGER {NEWS._REVISION_GUARD}")
        assert off < delete < on
        assert "WHERE category = 'news_reaction'" in do_block
        assert "TRUNCATE" not in do_block
    # the guard is never disabled outside those blocks
    outside = [s for s in conn.statements if not s.startswith("DO $retention$")]
    assert not any("DISABLE TRIGGER" in s for s in outside)
    assert "DISABLE TRIGGER" not in NEWS_SRC.replace(
        "DISABLE TRIGGER {_REVISION_GUARD}", ""
    )


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"revision_guard": "D"}, "not enabled"),
        ({"truncate_guard": None}, "missing or not enabled"),
        ({"foreign": 2}, "source or market"),
        (
            {"foreign": 1, "foreign_in": "market_event_revisions"},
            "market_event_revisions",
        ),
        (
            {"foreign": 1, "foreign_in": "market_event_ingestion_partitions"},
            "market_event_ingestion_partitions",
        ),
        ({"foreign": 1, "foreign_in": "market_events"}, "market_events"),
        ({"pointed": 5}, "market_event_sources"),
    ],
)
def test_news_purge_refuses_an_unexpected_shape_before_deleting(
    kwargs, message
) -> None:
    conn = _news_conn(**kwargs)
    with pytest.raises(RuntimeError, match=message):
        NEWS._purge(conn)
    assert not any("DELETE FROM" in s for s in conn.statements)


def test_every_news_delete_carries_the_source_and_market_predicates() -> None:
    conn = _news_conn()
    NEWS._purge(conn)
    deletes = [s for s in conn.statements if "DELETE FROM" in s]
    assert deletes
    for statement in deletes:
        if statement.startswith("DO $retention$"):
            assert "source = 'benzinga'" in statement and "market = 'us'" in statement
        elif "market_event_values" in statement:
            # the values are selected through their events, which carry the predicates
            assert "source = :source AND market = :market" in statement
        else:
            assert "source = :source" in statement and "market = :market" in statement


def test_toss_backup_instructions_do_not_rely_on_a_bare_pg_dump_of_the_hypertable() -> (
    None
):
    assert "omits the chunks" in TOSS_SRC
    assert "create_hypertable" in TOSS_SRC


def test_news_purge_never_selects_other_categories() -> None:
    assert NEWS._CATEGORY == "news_reaction"
    for table in ("market_event_revisions", "market_events"):
        # id windows are computed over the approved category, source and market only
        conn = _news_conn()
        NEWS._id_windows(conn, table)
        sql = conn.statements[-1]
        assert "WHERE category = :category" in sql
        assert "source = :source AND market = :market" in sql


# ------------------------------------------------------------- no leftover callers
_REMOVED_NAMES = (
    "toss_minute_collector",
    "dart_minute_trigger",
    "backfill_kr_candles_1m_toss",
    "kr_candles_1m_toss",
    "toss_phase2.load",
    "benzinga_news_quantified",
    "ingest_benzinga_news_quantified",
    "BenzingaNewsQuantifiedClient",
)
# Migrations are history; the diagnostics/contract docs may name the retirement; this
# test file lists the names it checks for.
_CODE_ROOTS = ("app", "scripts", "research", "deploy", "config", "tests")


def test_no_code_or_deploy_file_still_references_the_removed_pieces() -> None:
    offenders: list[str] = []
    for root in _CODE_ROOTS:
        for path in (ROOT / root).rglob("*"):
            if not path.is_file() or path.suffix not in {".py", ".yaml", ".yml", ".sh"}:
                continue
            if path == Path(__file__).resolve() or "__pycache__" in path.parts:
                continue
            if path == ROOT / "tests/research/toss_phase2/test_migration.py":
                continue  # pins the original 20260804 creation migration (history)
            text = path.read_text(encoding="utf-8", errors="ignore")
            for name in _REMOVED_NAMES:
                if name in text:
                    offenders.append(f"{path.relative_to(ROOT)}: {name}")
    assert offenders == []


def test_the_removed_files_are_gone() -> None:
    for relative in (
        "app/services/research_candles/toss_minute_collector.py",
        "app/services/research_candles/dart_minute_trigger.py",
        "scripts/backfill_kr_candles_1m_toss.py",
        "research/toss_phase2/load.py",
        "app/services/benzinga_news_quantified",
        "scripts/ingest_benzinga_news_quantified.py",
        "deploy/dagu/at-benzinga-news-quantified",
        "docs/runbooks/kr-candles-1m-toss-collector.md",
    ):
        assert not (ROOT / relative).exists(), relative


def test_the_opt_in_exclusion_still_hides_the_retired_category() -> None:
    from app.services.market_events.taxonomy import CATEGORIES, OPT_IN_CATEGORIES

    assert OPT_IN_CATEGORIES == frozenset({"news_reaction"})
    assert "news_reaction" in CATEGORIES


def test_sqlalchemy_text_is_importable_for_the_fakes() -> None:
    # The fakes stringify sa.text() objects; guard against a silent API change.
    assert str(sa.text("SELECT 1")) == "SELECT 1"


@pytest.mark.parametrize("source", [SHORT_SRC, NEWS_SRC])
def test_trigger_state_is_read_as_text_not_the_internal_char_type(source: str) -> None:
    assert "tgenabled::text" in source
    assert (
        "tgenabled FROM" not in source
        and "tgenabled "
        not in source.replace("tgenabled::text", "")
        .split("def _check_shape")[1]
        .split("def ")[0]
    )


def test_retention_reads_the_guard_state_as_text() -> None:
    import inspect

    assert "tgenabled::text" in inspect.getsource(retention.guard_is_enabled)


def test_toss_drop_takes_the_exclusive_lock_before_the_cutoff_check_and_keeps_it(
    monkeypatch,
) -> None:
    conn = _toss_conn()
    executed: list[str] = []
    monkeypatch.setattr(TOSS.op, "get_bind", lambda: conn)
    monkeypatch.setattr(TOSS.op, "execute", lambda sql: executed.append(str(sql)))
    monkeypatch.setattr(
        TOSS.op, "get_context", lambda: type("C", (), {"as_sql": False})()
    )
    TOSS.upgrade()
    sql = conn.statements
    lock_timeout = next(i for i, s in enumerate(sql) if "SET LOCAL lock_timeout" in s)
    lock = next(i for i, s in enumerate(sql) if "ACCESS EXCLUSIVE MODE" in s)
    cutoff = next(i for i, s in enumerate(sql) if "retrieved_at >=" in s)
    assert lock_timeout < lock < cutoff
    assert "LOCK TABLE research.kr_candles_1m_toss IN ACCESS EXCLUSIVE" in sql[lock]
    assert "ONLY" not in sql[lock]  # the chunks are locked too
    # the drops come after the check, on the same connection/transaction
    assert executed[-1] == "DROP TABLE research.kr_candles_1m_toss"


def test_toss_drop_does_not_drop_when_the_lock_cannot_be_taken(monkeypatch) -> None:
    class _Lock(FakeConn):
        def execute(self, statement, params=None):
            if "ACCESS EXCLUSIVE" in str(statement):
                raise RuntimeError("lock timeout")
            return super().execute(statement, params)

    conn = _Lock(_toss_conn().answer)
    executed: list[str] = []
    monkeypatch.setattr(TOSS.op, "get_bind", lambda: conn)
    monkeypatch.setattr(TOSS.op, "execute", lambda sql: executed.append(str(sql)))
    monkeypatch.setattr(
        TOSS.op, "get_context", lambda: type("C", (), {"as_sql": False})()
    )
    with pytest.raises(RuntimeError, match="lock timeout"):
        TOSS.upgrade()
    assert executed == []


def test_toss_restore_procedure_is_one_documented_sequence() -> None:
    for needle in (
        "BACKUP AND RESTORE",
        "pg_dump --schema-only --table=research.kr_candles_1m_toss",
        "REPEATABLE READ",
        "ts_insert_blocker",
        "create_hypertable",
        "chunk_time_interval",
        "INTERVAL '7 days'",
        "CAGG_SPECS",
        "rehearses the restore",
    ):
        assert needle in TOSS_SRC, needle
    # the downgrade warning points at that procedure instead of repeating a variant
    assert "BACKUP AND RESTORE procedure" in TOSS_SRC.split("def downgrade")[1]
