"""Migration shape for the Toss AI signal store (hk 7857)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[3]
MIGRATION = REPO / "alembic" / "versions" / "20261201_hk7857_toss_ai_signals.py"


def _migration():
    spec = importlib.util.spec_from_file_location("hk7857_migration", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_is_additive_insert_only_and_refuses_downgrade_with_rows() -> None:
    text = MIGRATION.read_text(encoding="utf-8")
    assert 'revision: str = "20261201_hk7857_toss_ai"' in text
    assert "down_revision" in text
    assert "cannot downgrade nonempty Toss AI table" in text
    assert "GRANT SELECT, INSERT ON" in text
    assert "GRANT UPDATE" not in text and "GRANT DELETE" not in text
    guard = "\n".join(_migration().GUARD_DDL)
    for table in ("toss_ai_signals", "toss_ai_signal_news"):
        assert f"trg_{table}_insert_only BEFORE UPDATE OR DELETE" in guard
        assert f"trg_{table}_no_truncate BEFORE TRUNCATE" in guard
    assert "ix_toss_ai_signals_first_received_at" in text
    assert "ix_toss_ai_signals_symbol_first_received" in text
    assert "ix_toss_ai_signals_symbol_observed" in text
    assert 'sa.Column("base_date", sa.Date(), nullable=True)' in text
    assert '"ingested_at"' in text and 'server_default=sa.text("now()")' in text
    # Only the news table keeps its own provider_created_at; the signal row
    # names the provider time observed_at for its hk 7859 consumer.
    assert (
        text.count(
            'sa.Column("provider_created_at", sa.TIMESTAMP(timezone=True), nullable=True)'
        )
        == 1
    )


def test_the_ci_schema_bootstrap_loads_the_insert_only_guard() -> None:
    from tests._schema_bootstrap import _DDL_STATEMENTS

    joined = "\n".join(_DDL_STATEMENTS)
    assert "trg_toss_ai_signals_insert_only" in joined
    assert "trg_toss_ai_signal_news_no_truncate" in joined


def test_down_revision_follows_hk7826() -> None:
    text = MIGRATION.read_text(encoding="utf-8")
    assert (
        'down_revision: str | Sequence[str] | None = "20261201_hk7826_toss_flow"'
        in text
    )


def test_the_store_shape_matches_the_hk7859_consumer_query() -> None:
    """event_direction._TOSS_AI names these columns; base_date is a real DATE."""
    from sqlalchemy import Date

    from app.models.toss_ai_signals import TossAISignal
    from app.services.candidate_scoring import event_direction

    columns = TossAISignal.__table__.columns
    for name in (
        "symbol",
        "base_date",
        "signal_direction",
        "observed_at",
        "first_received_at",
    ):
        assert name in columns, name
        assert f" {name}" in event_direction._TOSS_AI.replace("\n", " ")
    assert isinstance(columns["base_date"].type, Date)
    assert "provider_created_at" not in columns
