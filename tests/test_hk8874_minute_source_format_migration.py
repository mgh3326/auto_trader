"""hk 8874: minute ``source`` closed lists become one format check (offline shape).

Renders the migration's SQL without a database: the four CHECKs (public and
research, KR and US) are replaced by the format, each is added NOT VALID and
then validated, downgrade restores the exact old constraint names and lists and
refuses while another value exists, and the Postgres pattern equals the Python
``SOURCE_FORMAT``. The live round trip is in the CI DB test
``tests/services/research_candles/test_minute_source_format_db.py``.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

from app.services.research_candles import minute_ingest as mi

REPO = Path(__file__).resolve().parents[1]
MIGRATION = REPO / "alembic/versions/20261213_hk8874_minute_source_format.py"


def _load():
    spec = importlib.util.spec_from_file_location("hk8874_minute_source", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _render(step: str) -> list[str]:
    module = _load()
    captured: list[str] = []
    module.op = SimpleNamespace(execute=lambda sql: captured.append(str(sql)))
    getattr(module, step)()
    return captured


TABLES = (
    "public.kr_candles_1m",
    "public.us_candles_1m",
    "research.kr_candles_1m",
    "research.us_candles_1m",
)


def test_chain_follows_the_current_head() -> None:
    module = _load()
    assert module.revision == "20261213_hk8874_minute_source_format"
    assert module.down_revision == "20261214_hk8865_ft_minute_grants"


def test_upgrade_swaps_each_closed_list_for_a_format_check() -> None:
    statements = _render("upgrade")
    assert len(statements) == len(TABLES)
    for table, sql in zip(TABLES, statements, strict=True):
        assert f"to_regclass('{table}') IS NULL" in sql
        assert "ILIKE '%source%'" in sql  # drops the old closed-list CHECK by content
        assert "NOT VALID" in sql
        assert "VALIDATE CONSTRAINT" in sql
        assert "KIWOOM" not in sql and "YAHOO" not in sql  # no closed list left behind
    assert all("source ~ ''^[A-Z][A-Z0-9_]{1,23}$''" in sql for sql in statements)


def test_postgres_pattern_is_the_python_source_format() -> None:
    module = _load()
    assert module.SOURCE_FORMAT == "^" + mi.SOURCE_FORMAT.pattern + "$"


def test_downgrade_restores_old_names_and_lists() -> None:
    statements = _render("downgrade")
    assert len(statements) == len(TABLES)
    expected = {
        "public.kr_candles_1m": "kr_candles_1m_source_check",
        "public.us_candles_1m": "us_candles_1m_source_check",
        "research.kr_candles_1m": "ck_research_kr_candles_1m_source",
        "research.us_candles_1m": "ck_research_us_candles_1m_source",
    }
    for table, sql in zip(TABLES, statements, strict=True):
        assert f"ADD CONSTRAINT {expected[table]} CHECK (source IN (" in sql
        assert "RAISE EXCEPTION" in sql
        assert "source NOT IN (" in sql
    assert "'NH'" not in "".join(statements)
    kr_public = statements[0]
    assert "'KIWOOM', 'KIS', 'TOSS', 'UNKNOWN'" in kr_public
    us_public = statements[1]
    assert "'KIS', 'TOSS', 'YAHOO', 'UNKNOWN'" in us_public
