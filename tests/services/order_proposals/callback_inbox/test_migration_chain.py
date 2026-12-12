"""W5 — the real Alembic chain, on a real, isolated PostgreSQL database.

Adversarial review R3, blocker 3. The sibling ``test_migration.py`` roundtrip
calls ``upgrade()``/``downgrade()`` as plain functions against a database whose
schema was built from ``Base.metadata``. That proves the DDL is reversible; it
proves nothing about the *chain* -- not that the revision applies from the
exact parent this branch is based on, not that ``alembic_version`` moves the
way it should, and not that a real ``alembic upgrade`` would succeed at all.

So this module drives the actual ``alembic`` CLI, in a subprocess, against a
scratch database created for this test and dropped afterwards:

    build the parent schema -> stamp 20260820_rob1290_reconcile
      -> upgrade head   (W5 tables + later additive tables live; stamp = current head)
      -> downgrade 20260820_rob1290_reconcile   (W5 table gone, version back)
      -> upgrade head   (idempotent; constraints live again)

R9 B19 asked for the parent to be reached by replaying the real chain from an
empty database rather than stamped. **That is not achievable on this repo's
test infrastructure, and the deviation is deliberate.** Replaying from base
runs `alembic/versions/*_timescale*.py`, which abort with

    timescaledb extension version % is below required minimum 2.8.1

CI's database service is `postgres:15-alpine` (`.github/workflows/test.yml`),
which has no TimescaleDB at all, so a base replay can never be green there.
That constraint is why every pre-existing migration roundtrip in this
repository -- `paper_cohort`, `paper_evaluation` -- uses the same
create_all-plus-stamp construction.

What this file does instead closes B19's actual complaint, which was that the
parent schema was never *constructed*: the scratch database is materialised
from `Base.metadata` (the real schema, all schemas, every table), the objects
this branch adds after the parent are dropped so the migration genuinely
creates them, and only then is the parent stamped. The upgrade, the
downgrade and the re-upgrade are all real `alembic` CLI invocations against
that real schema.

Nothing here touches the run-owned test database, and nothing touches a
production database: the scratch name carries its own prefix and a random
suffix, and the fixture refuses to drop anything that does not match it.
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator
from datetime import UTC
from typing import TypedDict

import pytest
import pytest_asyncio
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from sqlalchemy.engine import make_url

from app.models.rung_reason_vocabulary import RUNG_VOID_REASON_GROUPS
from app.services.buy_gate_ab_shadow.epoch import COLLECTION_EPOCH
from app.services.buy_gate_ab_shadow.spec import POLICY_PROJECTION
from app.services.buy_gate_ab_shadow.spec_v2 import (
    PINNED_POLICY_PROJECTION_SHA256_V2,
    PINNED_SPEC_SHA256_V2,
    POLICY_PROJECTION_V2,
)
from app.services.buy_gate_ab_shadow.termination import ROB_1301_TERMINATION
from tests._run_owned_database import validate_run_owned_database_url
from tests._schema_bootstrap import metadata_tables_without_decision_evidence

pytestmark = [pytest.mark.integration, pytest.mark.slow]

_REPO = pathlib.Path(__file__).resolve().parents[4]
PARENT_REVISION = "20260820_rob1290_reconcile"
# The current single head, read from the migration scripts so that adding a
# migration does not require editing this test.
HEAD_REVISION = ScriptDirectory.from_config(
    AlembicConfig(str(_REPO / "alembic.ini"))
).get_current_head()

_SCRATCH_PREFIX = "w5_alembic_chain_"


class _CursorLiveObjects(TypedDict):
    constraints: list[str]
    indexes: list[str]
    columns: dict[str, tuple[str, str]]


def _scratch_name() -> str:
    return f"{_SCRATCH_PREFIX}{uuid.uuid4().hex[:12]}"


def _admin_kwargs(url, *, database: str) -> dict[str, object]:
    return {
        "user": url.username,
        "password": url.password,
        "host": url.host,
        "port": url.port,
        "database": database,
        "timeout": 15,
    }


#: Objects this branch adds *after* the parent revision. ``Base.metadata`` is
#: the current head, so they must be removed to reconstruct the parent-era
#: schema -- otherwise the migration collides with what create_all already
#: made. Same maintenance point the sibling roundtrip tests carry.
_POST_PARENT_TABLES: tuple[str, ...] = (
    # hk 6751 daily plan tables (children before parents).
    "review.daily_plan_row_links",
    "review.daily_plan_outcomes",
    "review.daily_plan_rows",
    "review.daily_plan_versions",
    "review.daily_plan_input_bundles",
    "review.daily_plan_heads",
    # hk 6503 KR trading flags (public schema, not review.*) is later than the parent.
    "kr_symbol_trading_flags",
    # hk 6786 market daily tables are later than the parent too.
    "public.kr_market_breadth",
    "public.kr_market_investor_net",
    "public.kr_market_deposit_credit",
    # hk 8034 investor-flow revision/intraday tables are migration-owned and later.
    "public.kr_market_investor_net_revisions",
    "public.kr_market_investor_intraday",
    # hk 7288 KR short/lending/credit tables are migration-owned and later than the parent.
    "public.kr_short_selling_daily",
    "public.kr_securities_lending_daily",
    "public.kr_credit_trades_daily",
    # hk 8200 KOFIA FreeSIS tables are migration-owned and later than the parent.
    "public.kofia_market_funds_daily",
    "public.kofia_credit_balance_daily",
    "public.kofia_securities_lending_daily",
    # hk 7347 KRX short-balance research table is migration-owned and later than the parent.
    "public.kr_krx_short_balance_daily",
    # hk 6586 KRX official daily table is migration-owned and also later than the parent.
    "public.krx_official_daily",
    "public.krx_official_daily_market_completions",
    "public.krx_short_daily",
    # hk 7356 Upbit candidate snapshots (rows reference snapshots, so first).
    "public.upbit_exec_candidate_rows",
    "public.upbit_exec_candidate_snapshots",
    # hk 7464 level plans (rows reference batches, so rows first).
    "public.level_plans",
    "public.level_plan_batches",
    # hk 8035 KR program-trading observations are migration-owned and later than the parent.
    "public.kr_program_trading_observations",
    # hk 8730 data-type financial tables are migration-owned and later than the parent.
    # The confirmations reference the revisions and observations, so they drop first.
    "public.financial_statement_confirmations",
    "public.financial_statement_values",
    "public.consensus_estimates",
    "public.collection_observations",
    "public.analyst_reports",
    # hk 5421 sleeve send records are migration-owned and later than the parent.
    "review.kiwoom_mock_sleeve_sends",
    # hk 6409 official-event backfill requests are later than the parent.
    "review.market_event_backfill_requests",
    "review.kis_us_inference_expiry_events",
    "review.account_external_flows",
    "review.account_value_snapshots",
    "review.mock_strategy_orders",
    # ROB-1263 dispatch evidence is post-parent; child must precede lineage.
    "review.kis_mock_dispatch_evidence",
    "review.kis_mock_dispatch_lineage",
    "review.protected_position_revisions",
    "review.protected_positions",
    "review.kiwoom_authority_cessation_receipts",
    "review.kiwoom_authority_attempts",
    "review.telegram_callback_recovery_cursor",
    "review.telegram_callback_inbox",
    "review.screener_pick_log",
    "review.buy_gate_ab_collection_epoch",
    "review.buy_gate_ab_experiment_termination",
    "review.buy_gate_ab_experiment_registration",
    "review.buy_gate_ab_collection_epoch_v2",
    "review.kiwoom_coordination_lifecycle",
    "review.fill_watch_context_outcomes",
    # Task 847 H5 durable state is later than this reconstructed boundary;
    # binance_h5_intents references binance_h5_signals, so it drops first.
    "review.binance_h5_intents",
    "review.binance_h5_signals",
    "review.binance_h5_lane_state",
    "review.binance_h5_opportunities",
    "review.binance_h5_nav_samples",
    "krx_after_market_eligibility",
    # #1120 quotes consumer tables are later than this reconstructed
    # boundary; their append-only triggers arrive only via alembic.
    "review.quotes_trigger_firings",
    "review.ladder_touch_events",
    # #1175 quarantine audit table is later than this boundary.
    "review.execution_ledger_quarantine_events",
    # #1250 kis_mock inference-expiry audit table is later than this boundary.
    "review.kis_mock_inference_expiry_events",
    # hk 5441: the evidence table references the journal, so it goes first.
    "review.execution_child_order_evidence",
    # ROB-1440 intent gateway tables are later than this boundary (child first).
    "review.execution_child_requests",
    "review.execution_intents",
    # hk 5441 mandate tables are later than this boundary. They reference the
    # sleeve tables below; the order_proposals.exit_handoff_id column that
    # references the handoffs is dropped before this loop.
    "review.execution_exit_handoffs",
    "review.execution_operator_exits",
    "review.execution_mandate_revocations",
    "review.execution_mandates",
    "review.execution_account_control",
    # ROB-1460 exit plan tables are later than this boundary.
    "review.lot_exit_plans",
    "review.mechanical_loss_cut_decisions",
    # hk 5528 mandate tables are later than this boundary and reference the
    # sleeve tables, so they drop first (children before parents; the
    # order_proposals mandate columns referencing the plans drop before).
    "review.mandate_plan_batch_members",
    "review.mandate_plan_batches",
    "review.mandate_cap_mutex",
    "review.mandate_basket_authority",
    "review.mandate_symbol_reservation_releases",
    "review.mandate_symbol_reservations",
    "review.mandate_plan_events",
    "review.mandate_plan_tranches",
    "review.mandate_plans",
    "review.mandate_activation_profiles",
    "review.mandate_terms",
    "review.mandate_approvals",
    "review.mandate_approval_requests",
    # hk 7456 shadow tables reference the sleeve and each other.
    "review.kis_us_day_shadow_children",
    "review.kis_us_day_shadow_intents",
    "review.kis_us_day_shadow_mandates",
    # ROB-1470 sleeve tables are later than this boundary (versions first; the
    # order_proposals.sleeve_id column referencing them is dropped before).
    "review.strategy_sleeve_versions",
    "review.strategy_sleeves",
    # hk 4703 Kiwoom mock ledgers are later than this boundary; neither table
    # references the other, so their drop order is free.
    "review.kiwoom_mock_signal_ledger",
    "review.kiwoom_mock_order_ledger",
    # hk 5946 futures mock ledgers are later than this boundary (independent tables).
    "review.kis_futures_mock_signal_ledger",
    "review.kis_futures_mock_order_ledger",
    # hk 6154 momentum run-status table is later than this boundary.
    "invest_momentum_event_runs",
    # hk 4702 trend state tables are later than this boundary (intents first).
    "review.binance_trend_intents",
    "review.binance_trend_signals",
    # hk 7369 USD-M income evidence table is later than this boundary.
    "review.binance_usdm_income",
    # hk 6508 FnGuide tables are later than this boundary (children first).
    "fnguide_reports",
    "fnguide_values",
    "fnguide_snapshots",
    # hk 6513 provider revision log is later than this boundary (no FKs).
    "market_event_revisions",
    # hk 6406 provenance is later than this boundary.
    "market_event_sources",
)


@pytest_asyncio.fixture
async def scratch_database() -> AsyncIterator[str]:
    """A private database holding the real parent-era schema."""
    import asyncpg
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    import app.models  # noqa: F401  (register current-head ORM tables)
    from app.models.base import Base

    base = validate_run_owned_database_url(os.environ["DATABASE_URL"])
    name = _scratch_name()
    try:
        admin = await asyncpg.connect(**_admin_kwargs(base, database="postgres"))
        try:
            await admin.execute(f'CREATE DATABASE "{name}"')
        finally:
            await admin.close()

        url = base.set(database=name)
        engine = create_async_engine(url.render_as_string(hide_password=False))
        try:
            async with engine.begin() as connection:
                for schema in ("paper", "research", "review"):
                    await connection.execute(
                        text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
                    )
                await connection.run_sync(
                    Base.metadata.create_all,
                    tables=metadata_tables_without_decision_evidence(),
                )
                # The new alert ORM tables belong to a later migration boundary.
                await connection.execute(
                    text("DROP TABLE research.tradingview_alert_duplicates")
                )
                await connection.execute(text("DROP TABLE research.tradingview_alerts"))
                # hk 7857 tables are migration-owned but current metadata creates
                # them here; drop them so the upgrade chain exercises their DDL.
                await connection.execute(text("DROP TABLE public.toss_ai_signal_news"))
                await connection.execute(text("DROP TABLE public.toss_ai_signals"))
                # hk 8469 approval channel is post-boundary metadata.
                await connection.execute(
                    text(
                        "ALTER TABLE review.order_proposals "
                        "DROP CONSTRAINT IF EXISTS "
                        "ck_order_proposals_order_proposals_approval_channel, "
                        "DROP COLUMN IF EXISTS approval_channel"
                    )
                )
                # hk 6784 fee fields are post-parent columns materialized by
                # current metadata; let the migration add them during replay.
                await connection.execute(
                    text(
                        "ALTER TABLE review.alpaca_paper_order_ledger "
                        "DROP CONSTRAINT IF EXISTS alpaca_paper_ledger_fee_evidence_reason, "
                        "DROP COLUMN IF EXISTS fee_evidence_reason, "
                        "DROP COLUMN IF EXISTS net_received_qty, "
                        "ALTER COLUMN fee_amount TYPE NUMERIC(20, 4)"
                    )
                )
                # hk 6750 is newer than this reconstructed boundary; its table
                # must be created by the Alembic chain, not current metadata.
                await connection.execute(
                    text("DROP TABLE public.kr_market_close_summaries")
                )
                # hk 6674 publication fields are later than this reconstructed
                # parent boundary; current metadata already contains them.
                for column in (
                    "published_offset",
                    "published_at_raw",
                    "published_at",
                    "published_precision",
                    "published_at_reason",
                    "first_received_at",
                    "revised_at",
                    "provider_article_id",
                    "source_document_ids",
                ):
                    await connection.execute(
                        text(
                            f"ALTER TABLE news_articles DROP COLUMN IF EXISTS {column}"
                        )
                    )
                for table, column in (
                    ("news_article_related_symbols", "relation_type"),
                    ("news_article_related_symbols", "relation_evidence"),
                    ("research_reports", "first_received_at"),
                    ("research_reports", "published_date"),
                    ("research_reports", "revised_at"),
                ):
                    await connection.execute(
                        text(f"ALTER TABLE {table} DROP COLUMN IF EXISTS {column}")
                    )
                # hk 4178's detail column is after this parent boundary.
                await connection.execute(
                    text(
                        "ALTER TABLE review.live_order_ledger DROP COLUMN last_reconcile_detail"
                    )
                )
                # hk 5528: the mandate binding columns reference a post-parent
                # table, so they go before the table drops below.
                await connection.execute(
                    text(
                        "ALTER TABLE review.order_proposals "
                        "DROP COLUMN IF EXISTS mandate_plan_id, "
                        "DROP COLUMN IF EXISTS mandate_tranche_index"
                    )
                )
                # ROB-1470: the sleeve tag column references a post-parent
                # table, so it goes before the table drops below.
                await connection.execute(
                    text(
                        "ALTER TABLE review.order_proposals "
                        "DROP COLUMN IF EXISTS sleeve_id"
                    )
                )
                # hk 5441: same for the exit handoff tag column.
                await connection.execute(
                    text(
                        "ALTER TABLE review.order_proposals "
                        "DROP COLUMN IF EXISTS exit_handoff_id"
                    )
                )
                # hk 6786's triggers belong to the migration and must be
                # removed before the pre-parent tables are dropped below.
                for table in (
                    "kr_market_breadth",
                    "kr_market_investor_net",
                    "kr_market_deposit_credit",
                    "kr_market_investor_net_revisions",
                    "kr_market_investor_intraday",
                    "krx_official_daily",
                    # hk 8270: completion evidence has its own insert-only triggers.
                    "krx_official_daily_market_completions",
                    "krx_short_daily",
                ):
                    for suffix in ("insert_only", "no_truncate"):
                        await connection.execute(
                            text(
                                f"DROP TRIGGER IF EXISTS trg_{table}_{suffix} "
                                f"ON public.{table}"
                            )
                        )
                for table in _POST_PARENT_TABLES:
                    await connection.execute(text(f"DROP TABLE IF EXISTS {table}"))
                await connection.execute(
                    text(
                        "DROP FUNCTION IF EXISTS "
                        "public.kr_market_daily_reject_mutation()"
                    )
                )
                # hk 4186 (L5) execution_ledger basis columns are later than
                # this boundary; their CHECKs drop with them.
                for column in ("filled_at_basis", "fee_basis", "tax_amount"):
                    await connection.execute(
                        text(
                            "ALTER TABLE review.execution_ledger "
                            f"DROP COLUMN IF EXISTS {column}"
                        )
                    )
                # #1175 quarantine columns are later than this boundary;
                # their CHECKs drop with them and the migration adds all back.
                for column in (
                    "quarantined_by",
                    "quarantine_reason",
                    "quarantined_at",
                ):
                    await connection.execute(
                        text(
                            "ALTER TABLE review.execution_ledger "
                            f"DROP COLUMN IF EXISTS {column}"
                        )
                    )
                # hk 4187 (L6) trade_retrospectives.decision_id is later than
                # this boundary; its index drops with it and the migration adds
                # both back.
                await connection.execute(
                    text(
                        "ALTER TABLE review.trade_retrospectives "
                        "DROP COLUMN IF EXISTS decision_id"
                    )
                )
                # hk 6026 market_event columns are later than this boundary;
                # current metadata already contains them, so drop them and let
                # the migration add them back.
                for column in ("market_event", "market_event_observed_at"):
                    await connection.execute(
                        text(
                            "ALTER TABLE upbit_symbol_universe "
                            f"DROP COLUMN IF EXISTS {column}"
                        )
                    )
                # hk 6510 columns and index on the momentum snapshot table are
                # later than this boundary; current metadata already contains
                # them, so drop them and let the migration add them back.
                for column in ("asset_type", "first_received_at", "field_reasons"):
                    await connection.execute(
                        text(
                            "ALTER TABLE invest_momentum_event_snapshots "
                            f"DROP COLUMN IF EXISTS {column}"
                        )
                    )
                await connection.execute(
                    text(
                        "DROP INDEX IF EXISTS "
                        "ix_invest_momentum_event_snapshots_market_date_symbol"
                    )
                )
                # ROB-s257 E-2 is later than this reconstructed boundary.
                # Current metadata already contains its nullable observation
                # column, so drop it and let the migration add it back.
                await connection.execute(
                    text(
                        "ALTER TABLE review.order_proposal_rungs "
                        "DROP COLUMN void_reason_group"
                    )
                )
                # ROB-691 expired_at is later than this reconstructed
                # boundary.  Current metadata already contains the nullable
                # column, so drop it and let the migration add it back (the
                # widened status CHECK is recreated by the migration itself).
                await connection.execute(
                    text(
                        "ALTER TABLE review.toss_live_order_ledger "
                        "DROP COLUMN expired_at"
                    )
                )
                # Drop the hk 6513 provider evidence and hk 6406 event format
                # columns (and their CHECKs) before stamping the older boundary.
                for column in (
                    "provider_created_at",
                    "provider_created_raw",
                    "provider_updated_at",
                    "provider_updated_raw",
                    "first_received_at",
                    "published_at",
                    "published_date",
                    "published_offset",
                    "published_precision",
                    "revised_at",
                    "effective_at",
                    "relevance",
                    "relevance_state",
                    "relevance_basis",
                    "instrument_type",
                    "group_key",
                    "redistributable",
                    "symbols",
                    "backfilled",
                ):
                    await connection.execute(
                        text(
                            f"ALTER TABLE market_events DROP COLUMN IF EXISTS {column}"
                        )
                    )
        finally:
            await engine.dispose()

        yield url.render_as_string(hide_password=False)
    finally:
        assert name.startswith(_SCRATCH_PREFIX), name  # never drop anything else
        admin = await asyncpg.connect(**_admin_kwargs(base, database="postgres"))
        try:
            await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        finally:
            await admin.close()


def test_scratch_database_setup_cannot_bypass_its_bounded_cleanup() -> None:
    """A missing current-head table must fail assertions, not leak a scratch DB."""
    import ast
    import inspect
    import textwrap

    source = textwrap.dedent(inspect.getsource(scratch_database))
    tree = ast.parse(source)
    fixture = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef))
    lifecycle = next(node for node in fixture.body if isinstance(node, ast.Try))
    assert any(
        isinstance(node, ast.Yield)
        for statement in lifecycle.body
        for node in ast.walk(statement)
    )
    assert "DROP TABLE IF EXISTS {table}" in source
    assert "DROP DATABASE IF EXISTS" in "\n".join(
        ast.unparse(statement) for statement in lifecycle.finalbody
    )


def _alembic(*args: str, database_url: str) -> str:
    env = dict(os.environ)
    env["DATABASE_URL"] = database_url
    completed = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [sys.executable, "-m", "alembic", *args],
        capture_output=True,
        text=True,
        cwd=str(_REPO),
        env=env,
        timeout=300,
    )
    assert completed.returncode == 0, (
        f"alembic {' '.join(args)} failed ({completed.returncode})\n"
        f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
    )
    return completed.stdout


async def _stamped_revision(database_url: str) -> str | None:
    import asyncpg

    url = make_url(database_url)
    connection = await asyncpg.connect(
        **_admin_kwargs(url, database=url.database or "")
    )
    try:
        exists = await connection.fetchval(
            "SELECT to_regclass('public.alembic_version') IS NOT NULL"
        )
        if not exists:
            return None
        return await connection.fetchval("SELECT version_num FROM alembic_version")
    finally:
        await connection.close()


async def _table_exists(database_url: str) -> bool:
    import asyncpg

    url = make_url(database_url)
    connection = await asyncpg.connect(
        **_admin_kwargs(url, database=url.database or "")
    )
    try:
        return bool(
            await connection.fetchval(
                "SELECT to_regclass('review.telegram_callback_inbox') IS NOT NULL"
            )
        )
    finally:
        await connection.close()


async def _cursor_table_exists(database_url: str) -> bool:
    import asyncpg

    url = make_url(database_url)
    connection = await asyncpg.connect(
        **_admin_kwargs(url, database=url.database or "")
    )
    try:
        return bool(
            await connection.fetchval(
                "SELECT to_regclass('review.telegram_callback_recovery_cursor') IS NOT NULL"
            )
        )
    finally:
        await connection.close()


async def _epoch_table_exists(database_url: str) -> bool:
    import asyncpg

    url = make_url(database_url)
    connection = await asyncpg.connect(
        **_admin_kwargs(url, database=url.database or "")
    )
    try:
        return bool(
            await connection.fetchval(
                "SELECT to_regclass('review.buy_gate_ab_collection_epoch') IS NOT NULL"
            )
        )
    finally:
        await connection.close()


async def _lifecycle_tables_exist(database_url: str) -> bool:
    """ROB-1351's three additive lifecycle tables arrive as one boundary."""

    import asyncpg

    url = make_url(database_url)
    connection = await asyncpg.connect(
        **_admin_kwargs(url, database=url.database or "")
    )
    try:
        termination_exists = bool(
            await connection.fetchval(
                "SELECT to_regclass('review.buy_gate_ab_experiment_termination') "
                "IS NOT NULL"
            )
        )
        registration_exists = bool(
            await connection.fetchval(
                "SELECT to_regclass('review.buy_gate_ab_experiment_registration') "
                "IS NOT NULL"
            )
        )
        epoch_v2_exists = bool(
            await connection.fetchval(
                "SELECT to_regclass('review.buy_gate_ab_collection_epoch_v2') "
                "IS NOT NULL"
            )
        )
        return termination_exists and registration_exists and epoch_v2_exists
    finally:
        await connection.close()


async def _kiwoom_coordination_table_exists(database_url: str) -> bool:
    import asyncpg

    url = make_url(database_url)
    connection = await asyncpg.connect(
        **_admin_kwargs(url, database=url.database or "")
    )
    try:
        return bool(
            await connection.fetchval(
                "SELECT to_regclass('review.kiwoom_coordination_lifecycle') IS NOT NULL"
            )
        )
    finally:
        await connection.close()


async def _kiwoom_authority_tables_exist(database_url: str) -> bool:
    """ROB-1340's FK-ordered pair must appear and disappear together."""

    import asyncpg

    url = make_url(database_url)
    connection = await asyncpg.connect(
        **_admin_kwargs(url, database=url.database or "")
    )
    try:
        attempts = await connection.fetchval(
            "SELECT to_regclass('review.kiwoom_authority_attempts') IS NOT NULL"
        )
        receipts = await connection.fetchval(
            "SELECT to_regclass('review.kiwoom_authority_cessation_receipts') "
            "IS NOT NULL"
        )
        return bool(attempts and receipts)
    finally:
        await connection.close()


async def _assert_epoch_marker(database_url: str) -> None:
    """Verify the seeded seal and exercise its mutation rejection."""

    import asyncpg

    url = make_url(database_url)
    connection = await asyncpg.connect(
        **_admin_kwargs(url, database=url.database or "")
    )
    try:
        rows = await connection.fetch(
            "SELECT * FROM review.buy_gate_ab_collection_epoch ORDER BY id"
        )
        assert len(rows) == 1
        row = rows[0]
        assert row["id"] == 1
        assert row["experiment_id"] == COLLECTION_EPOCH.experiment_id
        assert row["epoch_id"] == COLLECTION_EPOCH.epoch_id
        assert row["addendum_version"] == COLLECTION_EPOCH.addendum_version
        assert row["collection_armed_at"] == (
            COLLECTION_EPOCH.collection_armed_at.astimezone(UTC)
        )
        assert row["collection_start"] == COLLECTION_EPOCH.collection_start
        assert row["collection_end_exclusive"] == (
            COLLECTION_EPOCH.collection_end_exclusive
        )
        assert row["collection_calendar_days"] == 28
        assert row["policy_projection_sha256"] == (
            COLLECTION_EPOCH.policy_projection_sha256
        )
        assert row["preregistration_spec_sha256"] == (
            COLLECTION_EPOCH.preregistration_spec_sha256
        )
        projection = row["policy_projection"]
        if isinstance(projection, str):
            projection = json.loads(projection)
        assert projection == POLICY_PROJECTION

        mutation_rejected = False
        try:
            await connection.execute(
                "UPDATE review.buy_gate_ab_collection_epoch "
                "SET collection_armed_at = collection_armed_at + interval '1 second' "
                "WHERE id = 1"
            )
        except asyncpg.PostgresError as exc:
            mutation_rejected = exc.sqlstate == "23001"
        assert mutation_rejected is True
    finally:
        await connection.close()


async def _assert_rob1351_lifecycle_records(database_url: str) -> None:
    """Exercise the terminal seed, v2 registration seed, and unarmed proof."""

    import asyncpg

    url = make_url(database_url)
    connection = await asyncpg.connect(
        **_admin_kwargs(url, database=url.database or "")
    )
    try:
        termination = await connection.fetchrow(
            "SELECT * FROM review.buy_gate_ab_experiment_termination WHERE id = 1"
        )
        assert termination is not None
        assert termination["experiment_id"] == ROB_1301_TERMINATION.experiment_id
        assert termination["epoch_id"] == ROB_1301_TERMINATION.epoch_id
        assert termination[
            "terminated_at"
        ] == ROB_1301_TERMINATION.terminated_at.astimezone(UTC)
        assert termination["reason"] == ROB_1301_TERMINATION.reason
        assert termination["decided_by"] == ROB_1301_TERMINATION.decided_by
        assert termination["carryover"] == "forbidden"
        assert termination["terminal_status"] == "INSUFFICIENT_SAMPLE"
        assert termination["terminal_outcome"] == "NO_FIRING"
        assert (
            termination["preregistration_spec_sha256"]
            == ROB_1301_TERMINATION.preregistration_spec_sha256
        )
        assert (
            termination["policy_projection_sha256"]
            == ROB_1301_TERMINATION.policy_projection_sha256
        )

        registration = await connection.fetchrow(
            "SELECT * FROM review.buy_gate_ab_experiment_registration WHERE id = 1"
        )
        assert registration is not None
        assert registration["experiment_id"] == "rob-1351-buy-gate-moderate-live"
        assert registration["spec_sha256"] == PINNED_SPEC_SHA256_V2
        assert (
            registration["policy_projection_sha256"]
            == PINNED_POLICY_PROJECTION_SHA256_V2
        )
        assert (
            registration["predecessor_experiment_id"]
            == ROB_1301_TERMINATION.experiment_id
        )
        assert registration["carryover"] == "forbidden"
        projection = registration["policy_projection"]
        if isinstance(projection, str):
            projection = json.loads(projection)
        assert projection == POLICY_PROJECTION_V2
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM review.buy_gate_ab_collection_epoch_v2"
            )
            == 0
        )

        for statement in (
            "UPDATE review.buy_gate_ab_experiment_termination "
            "SET terminal_status = 'NO_FIRING' WHERE id = 1",
            "UPDATE review.buy_gate_ab_experiment_registration "
            "SET carryover = 'forbidden' WHERE id = 1",
            "TRUNCATE review.buy_gate_ab_collection_epoch_v2",
        ):
            try:
                await connection.execute(statement)
            except asyncpg.PostgresError as exc:
                assert exc.sqlstate == "23001"
            else:
                raise AssertionError(
                    "ROB-1351 lifecycle evidence mutation was accepted"
                )
    finally:
        await connection.close()


async def _cursor_row_count(database_url: str) -> int:
    import asyncpg

    url = make_url(database_url)
    connection = await asyncpg.connect(
        **_admin_kwargs(url, database=url.database or "")
    )
    try:
        return int(
            await connection.fetchval(
                "SELECT count(*) FROM review.telegram_callback_recovery_cursor"
            )
        )
    finally:
        await connection.close()


async def _live_objects(database_url: str) -> dict[str, list[str]]:
    """The constraints and indexes PostgreSQL actually has after the upgrade."""
    import asyncpg

    url = make_url(database_url)
    connection = await asyncpg.connect(
        **_admin_kwargs(url, database=url.database or "")
    )
    try:
        constraints = await connection.fetch(
            "SELECT conname FROM pg_constraint "
            "WHERE conrelid = 'review.telegram_callback_inbox'::regclass "
            "ORDER BY conname"
        )
        indexes = await connection.fetch(
            "SELECT indexname FROM pg_indexes "
            "WHERE schemaname = 'review' "
            "AND tablename = 'telegram_callback_inbox' ORDER BY indexname"
        )
        return {
            "constraints": [row[0] for row in constraints],
            "indexes": [row[0] for row in indexes],
        }
    finally:
        await connection.close()


async def _cursor_live_objects(database_url: str) -> _CursorLiveObjects:
    """The cursor's exact singleton constraints after a real upgrade."""
    import asyncpg

    url = make_url(database_url)
    connection = await asyncpg.connect(
        **_admin_kwargs(url, database=url.database or "")
    )
    try:
        constraints = await connection.fetch(
            "SELECT conname FROM pg_constraint "
            "WHERE conrelid = 'review.telegram_callback_recovery_cursor'::regclass "
            "ORDER BY conname"
        )
        indexes = await connection.fetch(
            "SELECT indexname FROM pg_indexes "
            "WHERE schemaname = 'review' "
            "AND tablename = 'telegram_callback_recovery_cursor' ORDER BY indexname"
        )
        columns = await connection.fetch(
            "SELECT column_name, data_type, is_nullable "
            "FROM information_schema.columns "
            "WHERE table_schema = 'review' "
            "AND table_name = 'telegram_callback_recovery_cursor' "
            "ORDER BY ordinal_position"
        )
        return {
            "constraints": [row[0] for row in constraints],
            "indexes": [row[0] for row in indexes],
            "columns": {row[0]: (row[1], row[2]) for row in columns},
        }
    finally:
        await connection.close()


async def _assert_cursor_constraint_matrix(database_url: str) -> None:
    """Exercise singleton and ring bounds on the real migrated cursor table."""
    import asyncpg

    url = make_url(database_url)
    connection = await asyncpg.connect(
        **_admin_kwargs(url, database=url.database or "")
    )
    cases = (
        ("lower_bound", 1, 0, True),
        ("upper_bound", 1, 3, True),
        ("wrong_singleton", 2, 0, False),
        ("negative_tier", 1, -1, False),
        ("tier_past_ring", 1, 4, False),
    )
    try:
        for name, row_id, next_tier, expected in cases:
            try:
                await connection.execute(
                    "INSERT INTO review.telegram_callback_recovery_cursor "
                    "(id, next_tier, updated_at) VALUES ($1, $2, now())",
                    row_id,
                    next_tier,
                )
            except asyncpg.exceptions.CheckViolationError:
                accepted = False
            else:
                accepted = True
                await connection.execute(
                    "DELETE FROM review.telegram_callback_recovery_cursor WHERE id = $1",
                    row_id,
                )
            if accepted != expected:
                raise AssertionError(f"cursor constraint matrix mismatch: {name}")
    finally:
        await connection.close()


async def _terminal_check_rejects_a_retained_nonce(database_url: str) -> bool:
    """Exercise the real constraint, not its name."""
    import asyncpg

    url = make_url(database_url)
    connection = await asyncpg.connect(
        **_admin_kwargs(url, database=url.database or "")
    )
    try:
        try:
            await connection.execute(
                "INSERT INTO review.telegram_callback_inbox "
                "(job_id, update_digest, state, attempt_count, max_attempts, "
                " received_at, available_at, nonce) "
                "VALUES ($1, $2, 'succeeded', 0, 3, now(), now(), 'nonce123456')",
                uuid.uuid4(),
                uuid.uuid4().hex * 2,
            )
        except asyncpg.exceptions.CheckViolationError:
            return True
        return False
    finally:
        await connection.close()


async def _other_parent_tables_exist(database_url: str) -> bool:
    """Anti-vacuity: the parent-era schema is genuinely present."""
    import asyncpg

    url = make_url(database_url)
    connection = await asyncpg.connect(
        **_admin_kwargs(url, database=url.database or "")
    )
    try:
        for table in (
            "review.order_proposals",
            "review.order_proposal_rungs",
            "review.order_proposal_approval_batches",
        ):
            if not await connection.fetchval(
                f"SELECT to_regclass('{table}') IS NOT NULL"
            ):
                return False
        return True
    finally:
        await connection.close()


async def _insert_fill_handoff_context(database_url: str) -> uuid.UUID:
    """Put a real v1 provenance row through the migration rollback boundary."""
    import asyncpg

    url = make_url(database_url)
    entry_uuid = uuid.uuid4()
    connection = await asyncpg.connect(
        **_admin_kwargs(url, database=url.database or "")
    )
    try:
        await connection.execute(
            "INSERT INTO review.operator_session_context "
            "(entry_uuid, kst_date, market, entry_type, title, body, refs, created_by) "
            "VALUES ($1, current_date, 'crypto', 'open_question', 'rollback probe', "
            "'rollback probe', '{}'::jsonb, 'fill-event-handoff')",
            entry_uuid,
        )
    finally:
        await connection.close()
    return entry_uuid


async def _context_created_by(database_url: str, entry_uuid: uuid.UUID) -> str | None:
    import asyncpg

    url = make_url(database_url)
    connection = await asyncpg.connect(
        **_admin_kwargs(url, database=url.database or "")
    )
    try:
        value = await connection.fetchval(
            "SELECT created_by FROM review.operator_session_context WHERE entry_uuid = $1",
            entry_uuid,
        )
        return str(value) if value is not None else None
    finally:
        await connection.close()


async def _assert_rung_reason_schema(database_url: str) -> None:
    import asyncpg

    url = make_url(database_url)
    connection = await asyncpg.connect(
        **_admin_kwargs(url, database=url.database or "")
    )
    try:
        column = await connection.fetchrow(
            "SELECT data_type, is_nullable "
            "FROM information_schema.columns "
            "WHERE table_schema = 'review' "
            "AND table_name = 'order_proposal_rungs' "
            "AND column_name = 'void_reason_group'"
        )
        assert column is not None
        assert column["data_type"] == "text"
        assert column["is_nullable"] == "YES"
        check_definitions = await connection.fetch(
            "SELECT pg_get_constraintdef(c.oid) AS definition "
            "FROM pg_constraint AS c "
            "WHERE c.conrelid = 'review.order_proposal_rungs'::regclass "
            "AND c.contype = 'c' "
            "AND pg_get_constraintdef(c.oid) "
            "ILIKE '%void_reason_group%'",
        )
        assert len(check_definitions) == 1
        check_definition = check_definitions[0]["definition"]
        assert isinstance(check_definition, str)
        assert all(
            f"'{group}'" in check_definition for group in RUNG_VOID_REASON_GROUPS
        )
    finally:
        await connection.close()


async def _processing_check_rejects_a_missing_started_at(database_url: str) -> bool:
    """R9 B19 + R7 B11 — the new invariant, exercised on the real schema."""
    import asyncpg

    url = make_url(database_url)
    connection = await asyncpg.connect(
        **_admin_kwargs(url, database=url.database or "")
    )
    try:
        try:
            await connection.execute(
                "INSERT INTO review.telegram_callback_inbox "
                "(job_id, update_digest, state, attempt_count, max_attempts, "
                " received_at, available_at, started_at, chat_id, telegram_user_id, action, "
                " subject_short, dispatch_attempt_id, membership_revision, "
                " membership_digest, nonce) "
                "VALUES ($1, $2, 'processing', 1, 3, now(), now(), NULL, '42', '777', "
                "'op', '0123abcd', $3, 1, 'abcdefghijkl', 'nonce123456')",
                uuid.uuid4(),
                uuid.uuid4().hex * 2,
                uuid.uuid4(),
            )
        except asyncpg.exceptions.CheckViolationError:
            return True
        return False
    finally:
        await connection.close()


async def _active_telegram_user_id_constraint_matrix(
    database_url: str,
) -> tuple[bool, str | None]:
    """Return the valid control and exact CHECK that rejects a missing user."""
    import asyncpg

    url = make_url(database_url)
    connection = await asyncpg.connect(
        **_admin_kwargs(url, database=url.database or "")
    )
    try:
        valid_user_accepted = False
        try:
            await connection.execute(
                "INSERT INTO review.telegram_callback_inbox "
                "(job_id, update_digest, state, attempt_count, max_attempts, "
                " received_at, available_at, chat_id, telegram_user_id, action, "
                " subject_short, dispatch_attempt_id, membership_revision, "
                " membership_digest, nonce) "
                "VALUES ($1, $2, 'pending', 0, 3, now(), now(), '42', '777', "
                "'op', '0123abcd', $3, 1, 'abcdefghijkl', 'nonce123456')",
                uuid.uuid4(),
                uuid.uuid4().hex * 2,
                uuid.uuid4(),
            )
        except asyncpg.exceptions.CheckViolationError:
            valid_user_accepted = False
        else:
            valid_user_accepted = True

        try:
            await connection.execute(
                "INSERT INTO review.telegram_callback_inbox "
                "(job_id, update_digest, state, attempt_count, max_attempts, "
                " received_at, available_at, chat_id, telegram_user_id, action, "
                " subject_short, dispatch_attempt_id, membership_revision, "
                " membership_digest, nonce) "
                "VALUES ($1, $2, 'pending', 0, 3, now(), now(), '42', NULL, "
                "'op', '0123abcd', $3, 1, 'abcdefghijkl', 'nonce123456')",
                uuid.uuid4(),
                uuid.uuid4().hex * 2,
                uuid.uuid4(),
            )
        except asyncpg.exceptions.CheckViolationError as exc:
            return valid_user_accepted, exc.constraint_name
        return valid_user_accepted, None
    finally:
        await connection.close()


async def _attempt_budget_matrix(
    database_url: str,
) -> tuple[tuple[str, str, bool, bool], ...]:
    """Exercise R34's values on the real parent->head schema.

    Constraint-name parity is not enough here: the pre-R34 pair of names was
    present while a fixed-count row with a caller-supplied larger budget still
    passed.  This is intentionally the same all-state matrix as the ORM
    bootstrap test, but run after the real Alembic CLI reaches head.
    """
    import asyncpg

    url = make_url(database_url)
    connection = await asyncpg.connect(
        **_admin_kwargs(url, database=url.database or "")
    )
    cases: tuple[tuple[str, object, object, bool], ...] = (
        ("fixed_lower_boundary", 0, 3, True),
        ("fixed_unspent_retry", 2, 3, True),
        ("fixed_upper_boundary", 3, 3, True),
        ("max_above_fixed", 3, 4, False),
        ("max_below_fixed", 0, 1, False),
        ("zero_max", 0, 0, False),
        ("negative_max", 0, -1, False),
        ("negative_attempt", -1, 3, False),
        ("attempt_above_fixed_budget", 4, 3, False),
        ("attempt_above_declared_budget", 2, 1, False),
        ("null_attempt", None, 3, False),
        ("null_max", 0, None, False),
    )
    states = (
        "pending",
        "processing",
        "retry_wait",
        "succeeded",
        "discarded",
        "dead_letter",
    )
    results: list[tuple[str, str, bool, bool]] = []
    try:
        for state in states:
            for name, candidate_count, maximum, expected in cases:
                active = state in {"pending", "processing", "retry_wait"}
                try:
                    await connection.execute(
                        "INSERT INTO review.telegram_callback_inbox "
                        "(job_id, update_digest, state, attempt_count, max_attempts, "
                        "received_at, available_at, started_at, chat_id, telegram_user_id, action, "
                        "subject_short, dispatch_attempt_id, membership_revision, "
                        "membership_digest, nonce, error_class) "
                        "VALUES ($1, $2, $3, $4, $5, now(), now(), "
                        "CASE WHEN $3 = 'processing' THEN now() ELSE NULL END, "
                        "$6, $7, $8, $9, $10, $11, $12, $13, $14)",
                        uuid.uuid4(),
                        uuid.uuid4().hex * 2,
                        state,
                        candidate_count,
                        maximum,
                        "42" if active else None,
                        "777" if active else None,
                        "op" if active else None,
                        "0123abcd" if active else None,
                        uuid.uuid4() if active else None,
                        1 if active else None,
                        "abcdefghijkl" if active else None,
                        "nonce123456" if active else None,
                        "pre_core_failure" if state == "retry_wait" else None,
                    )
                except (
                    asyncpg.exceptions.CheckViolationError,
                    asyncpg.exceptions.NotNullViolationError,
                ):
                    accepted = False
                else:
                    accepted = True
                expected_for_state = (
                    state != "retry_wait"
                    if name == "fixed_upper_boundary"
                    else expected
                )
                results.append((state, name, accepted, expected_for_state))
    finally:
        await connection.close()
    return tuple(results)


async def _assert_attempt_budget_matrix(database_url: str) -> None:
    for state, name, accepted, expected in await _attempt_budget_matrix(database_url):
        if accepted != expected:
            raise AssertionError(f"attempt budget matrix mismatch: {state}::{name}")


async def _error_class_constraint_matrix(
    database_url: str,
) -> tuple[tuple[str, bool, bool], ...]:
    """Exercise the closed error-class vocabulary on the real upgraded table."""
    import asyncpg

    url = make_url(database_url)
    connection = await asyncpg.connect(
        **_admin_kwargs(url, database=url.database or "")
    )
    cases: tuple[tuple[str, str, bool], ...] = (
        ("attempt_budget_invalid", "attempt_budget_invalid", True),
        ("unknown", "r34_unknown_error_class", False),
    )
    results: list[tuple[str, bool, bool]] = []
    try:
        for name, error_class, expected in cases:
            try:
                await connection.execute(
                    "INSERT INTO review.telegram_callback_inbox "
                    "(job_id, update_digest, state, attempt_count, max_attempts, "
                    "received_at, available_at, error_class) "
                    "VALUES ($1, $2, 'dead_letter', 0, 3, now(), now(), $3::text)",
                    uuid.uuid4(),
                    uuid.uuid4().hex * 2,
                    error_class,
                )
            except asyncpg.exceptions.CheckViolationError:
                accepted = False
            else:
                accepted = True
            results.append((name, accepted, expected))
    finally:
        await connection.close()
    return tuple(results)


async def _assert_error_class_constraint_matrix(database_url: str) -> None:
    for name, accepted, expected in await _error_class_constraint_matrix(database_url):
        if accepted != expected:
            raise AssertionError(f"error-class vocabulary matrix mismatch: {name}")


async def _marker_check_rejects_a_verdict_without_entry(database_url: str) -> bool:
    """A recorded verdict with no handler entry must be unstorable."""
    import asyncpg

    url = make_url(database_url)
    connection = await asyncpg.connect(
        **_admin_kwargs(url, database=url.database or "")
    )
    try:
        try:
            await connection.execute(
                "INSERT INTO review.telegram_callback_inbox "
                "(job_id, update_digest, state, attempt_count, max_attempts, "
                " received_at, available_at, started_at, handler_completed_at, "
                " terminal_state_pending, chat_id, telegram_user_id, action, subject_short, "
                " dispatch_attempt_id, membership_revision, membership_digest, "
                " nonce) "
                "VALUES ($1, $2, 'processing', 1, 3, now(), now(), now(), now(), "
                "'succeeded', '42', '777', 'op', '0123abcd', $3, 1, 'abcdefghijkl', "
                "'nonce123456')",
                uuid.uuid4(),
                uuid.uuid4().hex * 2,
                uuid.uuid4(),
            )
        except asyncpg.exceptions.CheckViolationError:
            return True
        return False
    finally:
        await connection.close()


async def _assert_hk6302_legacy_writer_compatibility(database_url: str) -> None:
    """Old writers may omit relation additions; report receipt gets a DB default."""
    import asyncpg

    url = make_url(database_url)
    connection = await asyncpg.connect(
        **_admin_kwargs(url, database=url.database or "")
    )
    try:
        article_id = await connection.fetchval(
            "INSERT INTO news_articles (url, title, scraped_at, created_at) "
            "VALUES ($1, $2, now(), now()) RETURNING id",
            f"https://example.test/{uuid.uuid4()}",
            "migration compatibility",
        )
        await connection.execute(
            "INSERT INTO news_article_related_symbols "
            "(article_id, market, symbol, source, created_at) "
            "VALUES ($1, 'kr', '005930', 'legacy_writer', now())",
            article_id,
        )
        first_received_at = await connection.fetchval(
            "INSERT INTO research_reports (dedup_key, report_type, source) "
            "VALUES ($1, 'equity_research', 'legacy_writer') "
            "RETURNING first_received_at",
            f"legacy-{uuid.uuid4()}",
        )
        assert first_received_at is not None
    finally:
        await connection.close()


async def _outcome_constraint_matrix(
    database_url: str,
) -> tuple[tuple[str, bool, bool], ...]:
    """Run the R32 vocabulary matrix against the actual migrated table.

    Case names, rather than fixture values, are returned so a failure cannot
    echo the unknown lowercase slug or any payload fragment into test output.
    """
    import asyncpg

    url = make_url(database_url)
    connection = await asyncpg.connect(
        **_admin_kwargs(url, database=url.database or "")
    )
    cases: tuple[tuple[str, str | None, bool], ...] = (
        ("null", None, True),
        ("known", "approved", True),
        ("unclassified", "unclassified", True),
        ("unknown_valid_slug", "r32nonceopaquevalue", False),
        ("raw_known_prefix_payload", "approval_window:expired:opaque", False),
        ("unknown_prefix_payload", "unknown_outcome_family:opaque", False),
        ("uppercase", "APPROVED", False),
    )
    results: list[tuple[str, bool, bool]] = []
    try:
        for name, outcome, expected in cases:
            try:
                await connection.execute(
                    "INSERT INTO review.telegram_callback_inbox "
                    "(job_id, update_digest, state, attempt_count, max_attempts, "
                    "received_at, available_at, outcome) "
                    "VALUES ($1, $2, 'succeeded', 0, 3, now(), now(), $3::text)",
                    uuid.uuid4(),
                    uuid.uuid4().hex * 2,
                    outcome,
                )
            except asyncpg.exceptions.CheckViolationError:
                accepted = False
            else:
                accepted = True
            results.append((name, accepted, expected))
    finally:
        await connection.close()
    return tuple(results)


async def _assert_outcome_constraint_matrix(database_url: str) -> None:
    for name, accepted, expected in await _outcome_constraint_matrix(database_url):
        if accepted != expected:
            raise AssertionError(f"outcome vocabulary matrix mismatch: {name}")


def test_alembic_reports_exactly_one_head() -> None:
    """R3 B3 — asked of the CLI, not of a Python API that might differ."""
    output = (
        _alembic("heads", database_url=os.environ["DATABASE_URL"]).strip().splitlines()
    )
    heads = [line for line in output if line.strip()]
    assert len(heads) == 1, output
    assert heads[0].startswith(HEAD_REVISION), output


@pytest.mark.asyncio
async def test_the_real_chain_upgrades_downgrades_and_upgrades_again(
    scratch_database: str,
) -> None:
    """R9 B19 — real parent schema -> head -> parent -> head, all via the CLI."""
    # R23: the EXACT live set, not a subset. The previous `<=` check was
    # missing `handler_marker_order` entirely, so a constraint could vanish
    # from the migration without anything failing.
    expected_constraints = {
        "ck_telegram_callback_inbox_action",
        "ck_telegram_callback_inbox_active_reconstructable",
        "ck_telegram_callback_inbox_attempt_count",
        "ck_telegram_callback_inbox_error_class",
        "ck_telegram_callback_inbox_handler_marker_order",
        "ck_telegram_callback_inbox_max_attempts",
        "ck_telegram_callback_inbox_outcome",
        "ck_telegram_callback_inbox_processing_started_at",
        "ck_telegram_callback_inbox_retry_vocabulary",
        "ck_telegram_callback_inbox_retry_budget",
        "ck_telegram_callback_inbox_state",
        "ck_telegram_callback_inbox_terminal_scrubbed",
        "ck_telegram_callback_inbox_terminal_state_pending",
        "pk_telegram_callback_inbox",
        "uq_telegram_callback_inbox_job_id",
        "uq_telegram_callback_inbox_update_digest",
    }
    expected_cursor_constraints = {
        "ck_telegram_callback_recovery_cursor_id",
        "ck_telegram_callback_recovery_cursor_next_tier",
        "pk_telegram_callback_recovery_cursor",
    }

    # -- the parent-era schema really is there, minus what this branch adds --
    assert await _stamped_revision(scratch_database) is None
    assert await _other_parent_tables_exist(scratch_database) is True, (
        "the parent schema was not constructed; this test would prove nothing"
    )
    assert await _table_exists(scratch_database) is False
    assert await _cursor_table_exists(scratch_database) is False
    assert await _epoch_table_exists(scratch_database) is False
    assert await _lifecycle_tables_exist(scratch_database) is False
    assert await _kiwoom_coordination_table_exists(scratch_database) is False
    assert await _kiwoom_authority_tables_exist(scratch_database) is False
    _alembic("stamp", PARENT_REVISION, database_url=scratch_database)
    assert await _stamped_revision(scratch_database) == PARENT_REVISION
    assert await _table_exists(scratch_database) is False, (
        "the inbox table exists at the parent revision; the chain is not additive"
    )
    assert await _cursor_table_exists(scratch_database) is False, (
        "the recovery cursor exists at the parent revision; the chain is not additive"
    )
    assert await _epoch_table_exists(scratch_database) is False, (
        "the Q6 epoch exists at the parent revision; the chain is not additive"
    )
    assert await _lifecycle_tables_exist(scratch_database) is False, (
        "the ROB-1351 lifecycle tables exist at the parent revision; "
        "the chain is not additive"
    )
    assert await _kiwoom_coordination_table_exists(scratch_database) is False, (
        "the Kiwoom lifecycle table exists at the parent revision; "
        "the chain is not additive"
    )
    assert await _kiwoom_authority_tables_exist(scratch_database) is False, (
        "the Kiwoom authority tables exist at the parent revision; "
        "the chain is not additive"
    )

    async def _check_head_state() -> None:
        await _assert_rung_reason_schema(scratch_database)
        assert await _table_exists(scratch_database) is True
        assert await _cursor_table_exists(scratch_database) is True
        assert await _epoch_table_exists(scratch_database) is True
        assert await _lifecycle_tables_exist(scratch_database) is True
        assert await _kiwoom_coordination_table_exists(scratch_database) is True
        assert await _kiwoom_authority_tables_exist(scratch_database) is True
        await _assert_epoch_marker(scratch_database)
        await _assert_rob1351_lifecycle_records(scratch_database)
        assert await _cursor_row_count(scratch_database) == 0
        await _assert_cursor_constraint_matrix(scratch_database)
        assert await _cursor_row_count(scratch_database) == 0
        # This is deliberately performed before checking the revision label so
        # the inherited regex-only implementation fails on the actual database
        # behaviour, not merely because a revision label is absent.
        await _assert_outcome_constraint_matrix(scratch_database)
        await _assert_attempt_budget_matrix(scratch_database)
        await _assert_error_class_constraint_matrix(scratch_database)
        assert await _stamped_revision(scratch_database) == HEAD_REVISION
        objects = await _live_objects(scratch_database)
        live = {
            name
            for name in objects["constraints"]
            if name.startswith(("ck_telegram", "pk_telegram", "uq_telegram"))
        }
        assert live == expected_constraints, {
            "missing": sorted(expected_constraints - live),
            "unexpected": sorted(live - expected_constraints),
        }
        assert "ix_telegram_callback_inbox_state_available" in objects["indexes"], (
            objects["indexes"]
        )
        cursor_objects = await _cursor_live_objects(scratch_database)
        assert set(cursor_objects["constraints"]) == expected_cursor_constraints
        assert cursor_objects["indexes"] == ["pk_telegram_callback_recovery_cursor"]
        assert cursor_objects["columns"] == {
            "id": ("smallint", "NO"),
            "next_tier": ("smallint", "NO"),
            "updated_at": ("timestamp with time zone", "NO"),
        }
        assert await _terminal_check_rejects_a_retained_nonce(scratch_database) is True
        assert (
            await _processing_check_rejects_a_missing_started_at(scratch_database)
            is True
        )
        (
            valid_user_accepted,
            missing_user_constraint,
        ) = await _active_telegram_user_id_constraint_matrix(scratch_database)
        assert valid_user_accepted is True
        assert (
            missing_user_constraint
            == "ck_telegram_callback_inbox_active_reconstructable"
        )
        # R23: the marker-order constraint, exercised rather than merely named.
        assert (
            await _marker_check_rejects_a_verdict_without_entry(scratch_database)
            is True
        )

    # -- upgrade -------------------------------------------------------------
    _alembic("upgrade", "head", database_url=scratch_database)
    await _check_head_state()
    await _assert_hk6302_legacy_writer_compatibility(scratch_database)
    handoff_entry = await _insert_fill_handoff_context(scratch_database)
    assert (
        await _context_created_by(scratch_database, handoff_entry)
        == "fill-event-handoff"
    )

    # -- downgrade back to the exact parent ----------------------------------
    _alembic("downgrade", PARENT_REVISION, database_url=scratch_database)
    assert await _context_created_by(scratch_database, handoff_entry) == "system"
    assert await _stamped_revision(scratch_database) == PARENT_REVISION
    assert await _table_exists(scratch_database) is False
    assert await _cursor_table_exists(scratch_database) is False
    assert await _epoch_table_exists(scratch_database) is False
    assert await _lifecycle_tables_exist(scratch_database) is False
    assert await _kiwoom_coordination_table_exists(scratch_database) is False
    assert await _kiwoom_authority_tables_exist(scratch_database) is False

    # -- and up again --------------------------------------------------------
    _alembic("upgrade", "head", database_url=scratch_database)
    await _check_head_state()
    assert await _context_created_by(scratch_database, handoff_entry) == "system"
