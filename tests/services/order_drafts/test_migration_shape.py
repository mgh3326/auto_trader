"""hk 8543 — migration shape and the closed-vocabulary drift pin.

The database round trip is CI-only (``test_order_drafts_db.py``); this file needs
no database.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

from app.services.daily_plan.vocabulary import ACCOUNT_MODES
from app.services.level_plans.vocabulary import MARKETS, PLAN_SESSIONS
from app.services.order_drafts.vocabulary import (
    DRAFT_KINDS,
    EVENT_KINDS,
    SOURCES,
)
from scripts.export_market_data_schema import offline_sql

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[3]
MIGRATION = REPO / "alembic/versions/20261207_hk8543_order_drafts.py"
REVISION = "20261207_hk8543_order_drafts"
PARENT = "20261205_hk8500_upbit_level"
SKIP_REVISION = "20261209_hk8577_draft_skipped"
SKIP_MIGRATION = REPO / f"alembic/versions/{SKIP_REVISION}.py"
OPERATOR_REVISION = "20261221_hk8989_operator_draft"
VALIDATE_REVISION = "20261221_hk8989_draft_source_val"
OPERATOR_MIGRATION = REPO / f"alembic/versions/{OPERATOR_REVISION}.py"
VALIDATE_MIGRATION = REPO / f"alembic/versions/{VALIDATE_REVISION}.py"


def _load(name: str = "hk8543", path: Path = MIGRATION):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _downgrade_sql() -> str:
    migration = _load("hk8543_downgrade")
    migration.upgrade = migration.downgrade
    return offline_sql(migration)


def test_revision_chains_after_the_previous_head_and_stays_on_one_line() -> None:
    migration = _load("hk8543_chain")
    assert migration.revision == REVISION
    assert migration.down_revision == PARENT
    # alembic_version.version_num is VARCHAR(32) on production databases.
    assert len(REVISION) <= 32
    directory = ScriptDirectory.from_config(Config(str(REPO / "alembic.ini")))
    heads = directory.get_heads()
    assert len(heads) == 1, heads
    ancestry = {rev.revision for rev in directory.walk_revisions("base", heads[0])}
    assert {REVISION, PARENT, OPERATOR_REVISION, VALIDATE_REVISION} <= ancestry


def test_upgrade_creates_both_append_only_tables() -> None:
    upgrade = offline_sql(_load("hk8543_upgrade"))

    assert "CREATE TABLE review.order_drafts" in upgrade
    assert "CREATE TABLE review.order_draft_events" in upgrade
    for column in (
        "draft_key TEXT NOT NULL",
        "version INTEGER NOT NULL",
        "kind TEXT NOT NULL",
        "account_mode TEXT NOT NULL",
        "market TEXT NOT NULL",
        "symbol TEXT NOT NULL",
        "session TEXT NOT NULL",
        "side TEXT NOT NULL",
        "trigger JSONB",
        "limit_price NUMERIC(38, 12)",
        "quantity NUMERIC(38, 18)",
        "max_notional NUMERIC(38, 12)",
        "currency TEXT NOT NULL",
        "valid_until TIMESTAMP WITH TIME ZONE NOT NULL",
        "group_key TEXT NOT NULL",
        "source TEXT NOT NULL",
        "created_by TEXT NOT NULL",
    ):
        assert column in upgrade, column
    assert "UNIQUE (draft_key, version)" in upgrade
    assert "FOREIGN KEY" in upgrade
    assert "REFERENCES review.order_drafts" in upgrade
    assert "BEFORE UPDATE OR DELETE OR TRUNCATE ON review.order_drafts" in upgrade
    assert "BEFORE UPDATE OR DELETE OR TRUNCATE ON review.order_draft_events" in upgrade


def test_grants_are_conditional_and_insert_only() -> None:
    upgrade = offline_sql(_load("hk8543_grants"))

    assert "IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_app')" in upgrade
    assert "GRANT SELECT, INSERT ON review.order_drafts TO at_app" in upgrade
    assert "GRANT SELECT, INSERT ON review.order_draft_events TO at_app" in upgrade
    assert "GRANT USAGE ON SEQUENCE review.order_drafts_id_seq TO at_app" in upgrade
    assert (
        "GRANT USAGE ON SEQUENCE review.order_draft_events_id_seq TO at_app" in upgrade
    )
    assert "UPDATE ON review.order_drafts" not in upgrade
    assert "DELETE ON review.order_drafts" not in upgrade


def test_downgrade_locks_refuses_rows_then_drops() -> None:
    downgrade = _downgrade_sql()

    lock_at = downgrade.index("LOCK TABLE review.order_drafts")
    refuse_at = downgrade.index("cannot downgrade with stored order drafts")
    drop_events_at = downgrade.index("DROP TABLE review.order_draft_events")
    drop_drafts_at = downgrade.index("DROP TABLE review.order_drafts")
    function_at = downgrade.index("DROP FUNCTION review.reject_order_draft_mutation()")
    assert lock_at < refuse_at < drop_events_at < drop_drafts_at < function_at


@pytest.mark.parametrize("literal", DRAFT_KINDS)
def test_original_migration_repeats_the_closed_kind_list(literal: str) -> None:
    assert f"'{literal}'" in MIGRATION.read_text()


def test_the_skip_migration_widens_the_event_check_to_the_closed_list() -> None:
    migration = _load("hk8577_upgrade", SKIP_MIGRATION)
    assert migration.revision == SKIP_REVISION
    assert migration.down_revision == REVISION
    assert len(SKIP_REVISION) <= 32
    upgrade = offline_sql(migration)
    listed = ",".join(f"'{kind}'" for kind in EVENT_KINDS)
    assert f"CHECK (kind IN ({listed}))" in upgrade
    # The old CHECK is found by definition, never by an assumed name.
    assert "pg_get_constraintdef(oid) LIKE" in upgrade
    assert "superseded" in upgrade.split("DROP CONSTRAINT")[0]
    assert upgrade.index("DROP CONSTRAINT") < upgrade.index("ADD CONSTRAINT")
    assert "IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_app')" in upgrade
    assert "GRANT SELECT, INSERT ON review.order_draft_events TO at_app" in upgrade
    assert "DROP TRIGGER" not in upgrade
    assert "UPDATE ON review" not in upgrade


def test_the_skip_downgrade_refuses_while_a_skip_is_stored() -> None:
    migration = _load("hk8577_downgrade", SKIP_MIGRATION)
    migration.upgrade = migration.downgrade
    downgrade = offline_sql(migration)
    lock_at = downgrade.index("LOCK TABLE review.order_draft_events")
    refuse_at = downgrade.index("cannot downgrade with skipped order drafts")
    narrow_at = downgrade.index("CHECK (kind IN ('withdrawn','superseded'))")
    assert lock_at < refuse_at < narrow_at


@pytest.mark.parametrize("literal", ACCOUNT_MODES)
def test_migration_repeats_every_account_mode(literal: str) -> None:
    assert f"'{literal}'" in MIGRATION.read_text()


@pytest.mark.parametrize("literal", MARKETS)
def test_migration_repeats_every_market(literal: str) -> None:
    assert f"'{literal}'" in MIGRATION.read_text()


@pytest.mark.parametrize("literal", PLAN_SESSIONS)
def test_migration_repeats_every_session(literal: str) -> None:
    assert f"'{literal}'" in MIGRATION.read_text()


def test_operator_source_check_matches_vocabulary_and_validates_separately() -> None:
    widen = _load("operator_widen", OPERATOR_MIGRATION)
    validate = _load("operator_validate", VALIDATE_MIGRATION)
    assert validate.down_revision == widen.revision
    upgrade = offline_sql(widen)
    check = re.search(r"CHECK \(source IN \(([^)]+)\)\) NOT VALID", upgrade)
    assert check is not None
    assert tuple(re.findall(r"'([^']+)'", check[1])) == SOURCES
    assert "VALIDATE CONSTRAINT" not in upgrade
    assert "VALIDATE CONSTRAINT ck_order_drafts_source" in offline_sql(validate)


def test_operator_downgrade_locks_and_refuses_before_narrowing() -> None:
    widen = _load("operator_downgrade", OPERATOR_MIGRATION)
    widen.upgrade = widen.downgrade
    sql = offline_sql(widen)
    assert (
        sql.index("LOCK TABLE review.order_drafts")
        < sql.index("WHERE source = 'operator'")
        < sql.index("cannot downgrade with operator order drafts")
        < sql.index("DROP CONSTRAINT")
    )
