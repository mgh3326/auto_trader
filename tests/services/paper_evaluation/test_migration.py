from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import asyncpg
import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.config import settings
from app.core.db import AsyncSessionLocal
from app.models.base import Base
from app.models.paper_cohort import (
    PaperValidationCohort,
    PaperValidationCohortAssignment,
)
from app.models.paper_evaluation import (
    EvaluationConfig,
    EvaluationEpoch,
    EvaluationScorecard,
    EvaluationVerdict,
)
from app.models.research_backtest import ResearchBacktestRun, ResearchStrategyExperiment
from app.models.rung_reason_vocabulary import RUNG_VOID_REASON_GROUPS
from app.services.paper_evaluation.service import PaperEvaluationService, _request_hash
from tests._run_owned_database import validate_run_owned_database_url
from tests._schema_bootstrap import metadata_tables_without_decision_evidence
from tests.services.paper_evaluation.conftest import make_evaluation_config
from tests.services.paper_evaluation.test_integration import make_evidence

pytestmark = pytest.mark.integration

REPO = Path(__file__).resolve().parents[3]
MIGRATION = REPO / "alembic/versions/20260714_rob850_paper_evaluation.py"


async def _assert_rung_reason_schema(engine) -> None:
    async with engine.connect() as connection:
        column = (
            (
                await connection.execute(
                    text(
                        "SELECT data_type, is_nullable "
                        "FROM information_schema.columns "
                        "WHERE table_schema = 'review' "
                        "AND table_name = 'order_proposal_rungs' "
                        "AND column_name = 'void_reason_group'"
                    )
                )
            )
            .mappings()
            .one_or_none()
        )
        assert column is not None
        assert column["data_type"] == "text"
        assert column["is_nullable"] == "YES"
        check_definitions = (
            (
                await connection.execute(
                    text(
                        "SELECT pg_get_constraintdef(c.oid) "
                        "FROM pg_constraint AS c "
                        "WHERE c.conrelid = 'review.order_proposal_rungs'::regclass "
                        "AND c.contype = 'c' "
                        "AND pg_get_constraintdef(c.oid) "
                        "ILIKE '%void_reason_group%'"
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(check_definitions) == 1
        check_definition = check_definitions[0]
        assert isinstance(check_definition, str)
        assert all(
            f"'{group}'" in check_definition for group in RUNG_VOID_REASON_GROUPS
        )


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def test_migration_descends_from_latest_main_head_and_is_the_single_head() -> None:
    source = MIGRATION.read_text(encoding="utf-8")
    assert 'revision = "20260714_rob850_paper_evaluation"' in source
    assert 'down_revision = "20260714_rob878_shadow"' in source

    config = Config(str(REPO / "alembic.ini"))
    config.set_main_option("script_location", str(REPO / "alembic"))
    assert len(ScriptDirectory.from_config(config).get_heads()) == 1


def test_migration_defines_immutable_triggers() -> None:
    source = MIGRATION.read_text(encoding="utf-8")
    assert "reject_evaluation_mutation" in source
    assert "BEFORE UPDATE OR DELETE" in source
    assert "BEFORE TRUNCATE" in source


def test_migration_defines_all_tables_and_key_constraints() -> None:
    source = MIGRATION.read_text(encoding="utf-8")
    for required in (
        "evaluation_configs",
        "evaluation_epochs",
        "evaluation_scorecards",
        "evaluation_verdicts",
        "uq_evaluation_config_hash",
        "uq_evaluation_epoch_id",
        "uq_evaluation_epoch_identity",
        "uq_evaluation_epoch_lineage",
        "uq_evaluation_epoch_start",
        "uq_evaluation_scorecard_evaluation_view",
        "uq_evaluation_verdict_evaluation",
        "uq_evaluation_verdict_full_identity",
        "uq_evaluation_verdict_idempotency",
        "uq_paper_cohort_assignment_evaluation_identity",
        "fk_evaluation_epoch_cohort",
        "fk_evaluation_epoch_assignment",
        "fk_evaluation_epoch_assignment_identity",
        "fk_evaluation_epoch_cohort_lineage",
        "fk_evaluation_epoch_prior_lineage",
        "fk_evaluation_epoch_config",
        "fk_evaluation_scorecard_epoch_identity",
        "fk_evaluation_scorecard_verdict_identity",
        "fk_evaluation_verdict_epoch_identity",
        "ck_evaluation_scorecard_view_currency_consistency",
        "ck_evaluation_verdict_status",
        "ck_evaluation_epoch_reset_reason",
        "ck_evaluation_epoch_prior_not_self",
        "validate_evaluation_completeness",
    ):
        assert required in source


@pytest.mark.asyncio
async def test_real_postgresql_upgrade_downgrade_upgrade_single_head() -> None:
    base_url = validate_run_owned_database_url(settings.DATABASE_URL)
    if base_url.get_backend_name() != "postgresql":
        pytest.skip("ROB-850 migration acceptance requires PostgreSQL")
    database = f"rob850_migration_{uuid4().hex}"
    admin = await asyncpg.connect(
        user=base_url.username,
        password=base_url.password,
        host=base_url.host,
        port=base_url.port,
        database="postgres",
    )
    await admin.execute(f'CREATE DATABASE "{database}"')
    target_url = base_url.set(database=database)
    target_url_text = target_url.render_as_string(hide_password=False)
    engine = create_async_engine(target_url_text)
    try:
        import app.models.market_events  # noqa: F401

        async with engine.begin() as connection:
            for schema in ("paper", "research", "review"):
                await connection.execute(
                    text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
                )
            await connection.run_sync(
                Base.metadata.create_all,
                tables=metadata_tables_without_decision_evidence(),
            )
            # hk 7406 tables are migration-owned but current metadata creates
            # them here; drop them so the upgrade chain exercises their DDL.
            await connection.execute(
                text("DROP TABLE research.tradingview_alert_duplicates")
            )
            await connection.execute(text("DROP TABLE research.tradingview_alerts"))
            # hk 7857 tables are migration-owned but current metadata creates
            # them here; drop them so the upgrade chain exercises their DDL.
            await connection.execute(text("DROP TABLE public.toss_ai_signal_news"))
            await connection.execute(text("DROP TABLE public.toss_ai_signals"))
            # hk 6784 fee fields are post-boundary columns materialized by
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
            # hk 6750 is newer than this reconstructed boundary; its table is
            # present in current metadata but must be created by its migration.
            await connection.execute(
                text("DROP TABLE public.kr_market_close_summaries")
            )
            # hk 6751 tables are in Base.metadata. Drop children before parents.
            for table in (
                "daily_plan_row_links",
                "daily_plan_outcomes",
                "daily_plan_rows",
                "daily_plan_versions",
                "daily_plan_input_bundles",
                "daily_plan_heads",
            ):
                await connection.execute(text(f"DROP TABLE review.{table}"))
            # hk 6674 news columns are newer than the stamped boundary. Drop
            # current metadata columns so the migration can add them.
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
                    text(f"ALTER TABLE news_articles DROP COLUMN IF EXISTS {column}")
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
            # hk 8469 approval channel is post-boundary metadata; let its
            # migration add the column and CHECK.
            await connection.execute(
                text(
                    "ALTER TABLE review.order_proposals "
                    "DROP CONSTRAINT IF EXISTS "
                    "ck_order_proposals_order_proposals_approval_channel, "
                    "DROP COLUMN IF EXISTS approval_channel"
                )
            )
            # hk 4178 is newer than the stamped boundary. Remove the current
            # metadata objects so the migration creates and tests both of them.
            await connection.execute(
                text("DROP TABLE review.kis_us_inference_expiry_events")
            )
            await connection.execute(
                text(
                    "ALTER TABLE review.live_order_ledger DROP COLUMN last_reconcile_detail"
                )
            )
            # hk 5421 table is post-boundary metadata; let its migration create it.
            await connection.execute(text("DROP TABLE review.kiwoom_mock_sleeve_sends"))
            # hk 3800 tables are post-boundary metadata; let their migration create them.
            await connection.execute(text("DROP TABLE review.account_external_flows"))
            await connection.execute(text("DROP TABLE review.account_value_snapshots"))
            # ROB-1263 tables are post-boundary metadata, not parent objects.
            # Remove the evidence child before its lineage FK target.
            await connection.execute(
                text("DROP TABLE review.kis_mock_dispatch_evidence")
            )
            await connection.execute(
                text("DROP TABLE review.kis_mock_dispatch_lineage")
            )
            # Base metadata includes the current head, while this test stamps
            # ROB-850 and replays every later migration.
            await connection.execute(
                text("DROP TABLE research.strategy_learning_events")
            )
            # ROB-1109 is later than this reconstructed boundary. Current
            # metadata already contains its restored table, so remove it before
            # upgrading the post-ROB-850 chain.
            await connection.execute(
                text("DROP TABLE review.watch_order_intent_ledger")
            )
            # ROB-1036 is likewise later than this boundary; its three
            # append-only tables are already in Base.metadata.
            for table in (
                "invalid_sample_cleanup_lifecycle_events",
                "invalid_sample_cleanup_bindings",
                "sample_eligibility_decisions",
            ):
                await connection.execute(text(f"DROP TABLE review.{table}"))
            # Same for the kis_mock pre-submit signal ledger, added after this
            # boundary and already present in Base.metadata.
            await connection.execute(text("DROP TABLE review.kis_mock_signal_ledger"))
            # hk 4703 Kiwoom mock ledgers are later than this boundary and are
            # already in Base.metadata; drop them so the upgrade chain creates them.
            for table in ("kiwoom_mock_signal_ledger", "kiwoom_mock_order_ledger"):
                await connection.execute(text(f"DROP TABLE review.{table}"))
            # hk 5946 futures mock ledgers: same reason (later than this boundary,
            # already in Base.metadata; migration 20261121_hk5946_futures_mock
            # creates them).
            for table in (
                "kis_futures_mock_signal_ledger",
                "kis_futures_mock_order_ledger",
            ):
                await connection.execute(text(f"DROP TABLE review.{table}"))
            # These review tables are later than this reconstructed boundary
            # and already in Base.metadata; drop them so the upgrade chain
            # creates them instead of colliding.
            for table in (
                "protected_position_revisions",
                "protected_positions",
                "kiwoom_authority_cessation_receipts",
                "kiwoom_authority_attempts",
                "telegram_callback_recovery_cursor",
                "telegram_callback_inbox",
                "screener_pick_log",
                "buy_gate_ab_collection_epoch",
                "buy_gate_ab_experiment_termination",
                "buy_gate_ab_experiment_registration",
                "buy_gate_ab_collection_epoch_v2",
                "kiwoom_coordination_lifecycle",
            ):
                await connection.execute(text(f"DROP TABLE review.{table}"))
            # ROB-1286's repricing claim table is later than this boundary and
            # already in Base.metadata; drop it so the migration creates it.
            await connection.execute(
                text("DROP TABLE review.watch_event_repricing_claims")
            )
            # ROB-1283's decision_bucket column is later than this boundary and
            # is already materialized by create_all, so drop it (its CHECK and
            # index go with it) and let the migration add it back.
            await connection.execute(
                text("ALTER TABLE review.trade_forecasts DROP COLUMN decision_bucket")
            )
            # ROB-s257 E-2 is later than this reconstructed boundary. Current
            # metadata already contains its nullable observation column, so
            # drop it and let the migration add it back.
            await connection.execute(
                text(
                    "ALTER TABLE review.order_proposal_rungs "
                    "DROP COLUMN void_reason_group"
                )
            )
            # ROB-691 expired_at is later than this reconstructed boundary.
            # Current metadata already contains the nullable column, so drop
            # it and let the migration add it back (the widened status CHECK
            # is recreated by the migration itself).
            await connection.execute(
                text("ALTER TABLE review.toss_live_order_ledger DROP COLUMN expired_at")
            )
            # B1 loss-cut approval is later than this reconstructed boundary.
            # Remove its current-head tables and additive columns so the head
            # upgrade exercises the migration instead of colliding with
            # objects materialized by Base.metadata.create_all.
            await connection.execute(
                text("DROP TABLE review.order_proposal_approval_events")
            )
            await connection.execute(
                text("DROP TABLE review.order_proposal_loss_cut_scopes")
            )
            for column in (
                "publication_ref_digest",
                "evidence_hash",
                "scope_hash",
                "channel",
            ):
                await connection.execute(
                    text(
                        "ALTER TABLE review.order_proposal_approval_dispatch_attempts "
                        f"DROP COLUMN {column}"
                    )
                )
            for column in (
                "approved_by_subject",
                "approved_by_channel",
                "approval_dispatch_evidence_hash",
                "approval_dispatch_scope_hash",
                "approval_dispatch_channel",
            ):
                await connection.execute(
                    text(f"ALTER TABLE review.order_proposals DROP COLUMN {column}")
                )
            # Funding advisory is later than this reconstructed boundary. Drop
            # its current-head metadata tables so the additive migrations are
            # exercised by the upgrade chain instead of colliding with create_all.
            for table in (
                "funding_advisory_proposal_links",
                "funding_advisory_deliveries",
                "funding_advisory_revisions",
                "funding_advisories",
                "external_cash_declarations",
                "fill_watch_context_outcomes",
            ):
                await connection.execute(text(f"DROP TABLE review.{table}"))
            # #925 KRX after-market eligibility (public schema) is later than
            # this reconstructed boundary as well.
            await connection.execute(
                text("DROP TABLE public.krx_after_market_eligibility")
            )
            # #1120 quotes consumer tables are later than this reconstructed
            # boundary and already in Base.metadata; drop them so the
            # migration creates them (their append-only triggers arrive only
            # via alembic, not create_all).
            for table in (
                "quotes_trigger_firings",
                "ladder_touch_events",
            ):
                await connection.execute(text(f"DROP TABLE review.{table}"))
            # #1175 execution_ledger quarantine is later than this
            # reconstructed boundary: drop the audit table and the three
            # columns (their CHECKs go with them) so the migration adds them.
            await connection.execute(
                text("DROP TABLE review.execution_ledger_quarantine_events")
            )
            # #1250 kis_mock inference-expiry audit table is later too.
            await connection.execute(
                text("DROP TABLE review.kis_mock_inference_expiry_events")
            )
            # hk 5441: the handoff tag column references a later table, and the
            # evidence table references the journal, so both go first.
            await connection.execute(
                text("ALTER TABLE review.order_proposals DROP COLUMN exit_handoff_id")
            )
            await connection.execute(
                text("DROP TABLE review.execution_child_order_evidence")
            )
            # ROB-1440 intent gateway tables are later too (child first).
            await connection.execute(text("DROP TABLE review.execution_child_requests"))
            await connection.execute(text("DROP TABLE review.execution_intents"))
            # hk 5441 mandate tables are later too; they reference the sleeve
            # tables dropped further down.
            await connection.execute(text("DROP TABLE review.execution_exit_handoffs"))
            await connection.execute(text("DROP TABLE review.execution_operator_exits"))
            await connection.execute(
                text("DROP TABLE review.execution_mandate_revocations")
            )
            await connection.execute(text("DROP TABLE review.execution_mandates"))
            # hk 6409 backfill requests are later than the stamped boundary and
            # already in Base.metadata.
            await connection.execute(
                text("DROP TABLE review.market_event_backfill_requests")
            )
            await connection.execute(
                text("DROP TABLE review.execution_account_control")
            )
            # ROB-1474's table (including its indexes) is already in metadata.
            await connection.execute(text("DROP TABLE review.mock_strategy_orders"))
            # ROB-1460 exit plan tables are later too.
            await connection.execute(text("DROP TABLE review.lot_exit_plans"))
            await connection.execute(
                text("DROP TABLE review.mechanical_loss_cut_decisions")
            )
            # hk 5651 fence coordination tables are later than the boundary too.
            await connection.execute(text("DROP TABLE review.mandate_cap_mutex"))
            await connection.execute(text("DROP TABLE review.mandate_basket_authority"))
            # hk 5528 mandate tables are later too: the proposal binding columns
            # (their FK goes with them) before the tables, children first.
            await connection.execute(
                text(
                    "ALTER TABLE review.order_proposals "
                    "DROP COLUMN mandate_plan_id, DROP COLUMN mandate_tranche_index"
                )
            )
            await connection.execute(
                text("DROP TABLE review.mandate_plan_batch_members")
            )
            await connection.execute(text("DROP TABLE review.mandate_plan_batches"))
            await connection.execute(
                text("DROP TABLE review.mandate_symbol_reservation_releases")
            )
            await connection.execute(
                text("DROP TABLE review.mandate_symbol_reservations")
            )
            await connection.execute(text("DROP TABLE review.mandate_plan_events"))
            await connection.execute(text("DROP TABLE review.mandate_plan_tranches"))
            await connection.execute(text("DROP TABLE review.mandate_plans"))
            await connection.execute(
                text("DROP TABLE review.mandate_activation_profiles")
            )
            await connection.execute(text("DROP TABLE review.mandate_terms"))
            await connection.execute(text("DROP TABLE review.mandate_approvals"))
            await connection.execute(
                text("DROP TABLE review.mandate_approval_requests")
            )
            # hk 7456 shadow tables are newer than the stamped boundary.
            # Drop their FK chain before the sleeve table.
            for table in (
                "kis_us_day_shadow_children",
                "kis_us_day_shadow_intents",
                "kis_us_day_shadow_mandates",
            ):
                await connection.execute(text(f"DROP TABLE review.{table}"))
            # ROB-1470 sleeves are later too: the tag column (its FK goes with
            # it) before the tables it references.
            await connection.execute(
                text("ALTER TABLE review.order_proposals DROP COLUMN sleeve_id")
            )
            await connection.execute(text("DROP TABLE review.strategy_sleeve_versions"))
            await connection.execute(text("DROP TABLE review.strategy_sleeves"))
            # hk 6154 momentum run-status table is later than the boundary too.
            await connection.execute(text("DROP TABLE invest_momentum_event_runs"))
            # hk 6508 FnGuide tables are later too and already in Base.metadata
            # (children first); the migration adds them back.
            await connection.execute(text("DROP TABLE fnguide_reports"))
            await connection.execute(text("DROP TABLE fnguide_values"))
            await connection.execute(text("DROP TABLE fnguide_snapshots"))
            # hk 6503 KR trading flags table is later than the boundary too; it
            # is in Base.metadata, so create_all built it and the migration
            # would collide with "already exists" unless it is dropped here.
            await connection.execute(text("DROP TABLE kr_symbol_trading_flags"))
            # hk 6786 tables are newer than this stamped boundary and already
            # exist because current Base.metadata created them above. Drop them
            # so the migration can exercise the upgrade/downgrade round trip.
            kr_market_daily_tables = (
                "kr_market_breadth",
                "kr_market_investor_net",
                "kr_market_deposit_credit",
                # hk 8034: migration-owned, newer than the stamped boundary.
                "kr_market_investor_net_revisions",
                "kr_market_investor_intraday",
                "krx_official_daily",
                "krx_official_daily_market_completions",
                "krx_short_daily",
                # hk 8035: insert-only KR program-trading observations (create_all builds it).
                "kr_program_trading_observations",
                # hk 8730: data-type financial tables (create_all builds them).
                # The confirmations reference the revisions and observations: first.
                "financial_statement_confirmations",
                "financial_statement_values",
                "consensus_estimates",
                "collection_observations",
                "analyst_reports",
                # hk 7356: rows reference snapshots, so rows drop first.
                "upbit_exec_candidate_rows",
                "upbit_exec_candidate_snapshots",
                # hk 7464 level plans (rows reference batches, so rows drop first).
                "level_plans",
                "level_plan_batches",
            )
            for table in kr_market_daily_tables:
                for suffix in ("insert_only", "no_truncate"):
                    await connection.execute(
                        text(
                            f"DROP TRIGGER IF EXISTS trg_{table}_{suffix} "
                            f"ON public.{table}"
                        )
                    )
                await connection.execute(text(f"DROP TABLE public.{table}"))
            await connection.execute(
                text("DROP FUNCTION IF EXISTS public.kr_market_daily_reject_mutation()")
            )
            # hk 7288 KR short/lending/credit tables are migration-owned, newer than this
            # boundary, and created by create_all; drop them so the migration creates them.
            await connection.execute(text("DROP TABLE public.kr_short_selling_daily"))
            await connection.execute(
                text("DROP TABLE public.kr_securities_lending_daily")
            )
            await connection.execute(text("DROP TABLE public.kr_credit_trades_daily"))
            # hk 7347 KRX short-balance table is migration-owned and newer than this boundary.
            await connection.execute(
                text("DROP TABLE public.kr_krx_short_balance_daily")
            )
            # hk 8200 KOFIA FreeSIS tables are migration-owned and newer than this boundary.
            for table in (
                "kofia_market_funds_daily",
                "kofia_credit_balance_daily",
                "kofia_securities_lending_daily",
            ):
                await connection.execute(text(f"DROP TABLE public.{table}"))
            # hk 4702 trend state tables are later too (intents reference signals).
            await connection.execute(text("DROP TABLE review.binance_trend_intents"))
            await connection.execute(text("DROP TABLE review.binance_trend_signals"))
            # hk 7369 USD-M income evidence is later too; its append-only
            # triggers arrive only via alembic, not create_all.
            await connection.execute(text("DROP TABLE review.binance_usdm_income"))
            # hk 4186 (L5) execution_ledger basis columns are later too and
            # already in Base.metadata; drop them (their CHECKs go with them)
            # so the migration adds them back.
            for column in ("filled_at_basis", "fee_basis", "tax_amount"):
                await connection.execute(
                    text(f"ALTER TABLE review.execution_ledger DROP COLUMN {column}")
                )
            for column in ("quarantined_by", "quarantine_reason", "quarantined_at"):
                await connection.execute(
                    text(f"ALTER TABLE review.execution_ledger DROP COLUMN {column}")
                )
            # hk 4187 (L6) trade_retrospectives.decision_id is later too and
            # already in Base.metadata; drop it (its index goes with it) so the
            # migration adds it back.
            await connection.execute(
                text("ALTER TABLE review.trade_retrospectives DROP COLUMN decision_id")
            )
            # hk 6026 market_event columns on upbit_symbol_universe are later
            # than the stamped boundary and already in Base.metadata; drop them
            # so the migration adds them back.
            for column in ("market_event", "market_event_observed_at"):
                await connection.execute(
                    text(f"ALTER TABLE upbit_symbol_universe DROP COLUMN {column}")
                )
            # Drop hk 6406 provenance and the hk 6513 revision log (including
            # its hk 6406 columns). Dropping the current-row columns also
            # removes the hk 6406 CHECKs before Alembic recreates them.
            await connection.execute(text("DROP TABLE market_event_sources"))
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
                    text(f"ALTER TABLE market_events DROP COLUMN {column}")
                )
            await connection.execute(text("DROP TABLE market_event_revisions"))
            # hk 6510 columns and index on the momentum snapshot table are later
            # than the stamped boundary and already in Base.metadata; drop them
            # so the migration adds them back.
            for column in ("asset_type", "first_received_at", "field_reasons"):
                await connection.execute(
                    text(
                        f"ALTER TABLE invest_momentum_event_snapshots DROP COLUMN {column}"
                    )
                )
            await connection.execute(
                text(
                    "DROP INDEX IF EXISTS "
                    "ix_invest_momentum_event_snapshots_market_date_symbol"
                )
            )

        env = {**os.environ, "DATABASE_URL": target_url_text}

        def alembic(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [str(REPO / ".venv/bin/alembic"), *args],
                cwd=REPO,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )

        commands = (
            ("stamp", "20260714_rob850_paper_evaluation"),
            ("downgrade", "20260714_rob878_shadow"),
            ("upgrade", "head"),
            ("downgrade", "20260714_rob878_shadow"),
            ("upgrade", "head"),
        )
        for command in commands:
            completed = await asyncio.to_thread(alembic, *command)
            assert completed.returncode == 0, completed.stdout + completed.stderr
            if command == ("upgrade", "head"):
                await _assert_rung_reason_schema(engine)
        current = await asyncio.to_thread(alembic, "current")
        assert current.returncode == 0, current.stdout + current.stderr
        config = Config(str(REPO / "alembic.ini"))
        config.set_main_option("script_location", str(REPO / "alembic"))
        expected_head = ScriptDirectory.from_config(config).get_current_head()
        assert expected_head is not None
        assert current.stdout.strip().startswith(f"{expected_head} (head)")

        async with engine.connect() as connection:
            triggers = await connection.scalar(
                text(
                    "SELECT count(*) FROM pg_trigger AS t "
                    "JOIN pg_proc AS p ON p.oid = t.tgfoid "
                    "WHERE p.proname = 'reject_evaluation_mutation' "
                    "AND NOT t.tgisinternal"
                )
            )
            assert triggers == 8
    finally:
        await engine.dispose()
        await admin.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = $1 AND pid <> pg_backend_pid()",
            database,
        )
        await admin.execute(f'DROP DATABASE IF EXISTS "{database}"')
        await admin.close()


@pytest.mark.asyncio
async def test_evaluation_tables_update_delete_and_truncate_are_rejected(
    db_session: AsyncSession,
) -> None:
    nonce = uuid4().hex
    unique_config = make_evaluation_config(
        min_observations=int(nonce[:8], 16) + 1,
        min_fills=1,
        min_calendar_days=7,
        fill_timing="canonical_close",
    )
    base_evidence = make_evidence()
    evidence_template = replace(
        base_evidence,
        config=unique_config,
        epoch=base_evidence.epoch.model_copy(
            update={
                "config_hash": unique_config.config_hash(),
                "initial_equity": unique_config.initial_equity,
            }
        ),
    )
    config_hash = evidence_template.config.config_hash()
    experiment_hash = _hash(f"{nonce}:experiment")
    cohort_hash = _hash(nonce)
    epoch_id = f"epoch-{nonce}"
    assignment_id = f"assignment-{nonce}"
    validation_id = f"validation-{nonce}"
    experiment = ResearchStrategyExperiment(
        experiment_id=experiment_hash,
        strategy_key=f"strategy-{nonce}",
        strategy_version="strategy-v1",
        strategy_hash=_hash(f"{nonce}:strategy"),
        code_hash=_hash(f"{nonce}:code"),
        params_hash=_hash(f"{nonce}:params"),
        dataset_manifest_hash=_hash(f"{nonce}:dataset"),
        universe_hash=_hash(f"{nonce}:universe"),
        pit_hash=_hash(f"{nonce}:pit"),
        frozen_config_hash=config_hash,
        policy_hash=_hash(f"{nonce}:policy"),
        benchmark_hash=_hash(f"{nonce}:benchmark"),
        cost_hash=_hash(f"{nonce}:cost"),
        mdd_hash=_hash(f"{nonce}:mdd"),
        manifest={},
    )
    db_session.add(experiment)
    await db_session.flush()
    run = ResearchBacktestRun(
        run_id=f"run-{nonce}",
        strategy_name=experiment.strategy_key,
        exchange="binance",
        market="spot",
        timeframe="1m",
        runner="pytest",
        total_trades=1,
        profit_factor="1",
        max_drawdown="0",
        strategy_experiment_id=experiment.id,
        trial_index=1,
        trial_status="completed",
        trial_idempotency_key=f"trial-{nonce}",
    )
    db_session.add(run)
    await db_session.flush()

    cohort = PaperValidationCohort(
        cohort_id=f"cohort-{nonce}",
        cohort_hash=cohort_hash,
        venues=["binance", "alpaca"],
        symbols=["BTCUSDT", "ETHUSDT"],
        market="spot",
        leverage="1",
        interval="1m",
        required_lookback=30,
        max_capture_skew_ms=5_000,
        max_ticker_age_ms=5_000,
        capital_notional_usd="100",
        assignment_count=1,
        activated_at=datetime.now(UTC),
    )
    db_session.add(cohort)
    db_session.add(
        PaperValidationCohortAssignment(
            assignment_id=assignment_id,
            cohort_id=cohort.cohort_id,
            ordinal=0,
            role="champion",
            validation_id=validation_id,
            validation_version=1,
            experiment_id=experiment.experiment_id,
            source_backtest_run_id=run.id,
            strategy_version_id=experiment.strategy_version,
            target_weights={"BTCUSDT": "0.5", "ETHUSDT": "0.5"},
            experiment_hash=experiment.experiment_id,
            strategy_hash=experiment.strategy_hash,
            config_hash=experiment.frozen_config_hash,
            policy_hash=experiment.policy_hash,
            input_hash=_hash(f"{nonce}:input"),
        )
    )
    await db_session.flush()

    config = EvaluationConfig(
        config_hash=config_hash,
        schema_id="paper_evaluation_config.v1",
        formula_version="v1",
        currency_conversion_policy="none",
        payload=json.loads(evidence_template.config.model_dump_json()),
    )
    db_session.add(config)
    await db_session.flush()

    epoch = EvaluationEpoch(
        epoch_id=epoch_id,
        assignment_id=assignment_id,
        validation_id=validation_id,
        cohort_id=cohort.cohort_id,
        config_hash=config.config_hash,
        initial_equity={
            name.value: str(amount)
            for name, amount in evidence_template.config.initial_equity.items()
        },
        started_at=evidence_template.paper_window.start,
        experiment_hash=experiment_hash,
        cohort_hash=cohort_hash,
    )
    db_session.add(epoch)
    await db_session.flush()

    scorecard = EvaluationScorecard(
        evaluation_id=_hash(f"{nonce}:evaluation"),
        epoch_id=epoch.epoch_id,
        assignment_id=epoch.assignment_id,
        config_hash=config.config_hash,
        view_name="binance_broker",
        currency="USDT",
        experiment_hash=epoch.experiment_hash,
        cohort_hash=epoch.cohort_hash,
        metrics={"net_return_pct": "0.05"},
    )
    db_session.add(scorecard)
    for view_name, currency in (
        ("alpaca_broker", "USD"),
        ("canonical_shadow", "USDT"),
    ):
        db_session.add(
            EvaluationScorecard(
                evaluation_id=scorecard.evaluation_id,
                epoch_id=epoch.epoch_id,
                assignment_id=epoch.assignment_id,
                config_hash=config.config_hash,
                view_name=view_name,
                currency=currency,
                experiment_hash=epoch.experiment_hash,
                cohort_hash=epoch.cohort_hash,
                metrics={"net_return_pct": "0.05"},
            )
        )

    verdict = EvaluationVerdict(
        evaluation_id=_hash(f"{nonce}:evaluation"),
        epoch_id=epoch.epoch_id,
        assignment_id=epoch.assignment_id,
        config_hash=config.config_hash,
        idempotency_key=f"idem-{nonce}",
        request_hash=_hash(f"{nonce}:request"),
        verdict_status="insufficient_evidence",
        verdict_payload={"status": "insufficient_evidence"},
        experiment_hash=epoch.experiment_hash,
        cohort_hash=epoch.cohort_hash,
    )
    db_session.add(verdict)
    second_evaluation_id = _hash(f"{nonce}:evaluation-day-7")
    for view_name, currency in (
        ("binance_broker", "USDT"),
        ("alpaca_broker", "USD"),
        ("canonical_shadow", "USDT"),
    ):
        db_session.add(
            EvaluationScorecard(
                evaluation_id=second_evaluation_id,
                epoch_id=epoch.epoch_id,
                assignment_id=epoch.assignment_id,
                config_hash=config.config_hash,
                view_name=view_name,
                currency=currency,
                experiment_hash=epoch.experiment_hash,
                cohort_hash=epoch.cohort_hash,
                metrics={"evaluation_day": 7},
            )
        )
    db_session.add(
        EvaluationVerdict(
            evaluation_id=second_evaluation_id,
            epoch_id=epoch.epoch_id,
            assignment_id=epoch.assignment_id,
            config_hash=config.config_hash,
            idempotency_key=f"idem-day-7-{nonce}",
            request_hash=_hash(f"{nonce}:request-day-7"),
            verdict_status="gate_blocked",
            verdict_payload={"status": "gate_blocked", "evaluation_day": 7},
            experiment_hash=epoch.experiment_hash,
            cohort_hash=epoch.cohort_hash,
        )
    )
    await db_session.flush()
    assert (
        await db_session.scalar(
            select(func.count(EvaluationScorecard.id)).where(
                EvaluationScorecard.epoch_id == epoch.epoch_id
            )
        )
        == 6
    )
    assert (
        await db_session.scalar(
            select(func.count(EvaluationVerdict.id)).where(
                EvaluationVerdict.epoch_id == epoch.epoch_id
            )
        )
        == 2
    )
    config_pk = config.id
    epoch_pk = epoch.id
    scorecard_pk = scorecard.id
    verdict_pk = verdict.id
    await db_session.commit()

    race_evidence = replace(
        evidence_template,
        epoch=evidence_template.epoch.model_copy(
            update={
                "epoch_id": epoch_id,
                "assignment_id": assignment_id,
                "validation_id": validation_id,
                "cohort_id": cohort.cohort_id,
                "config_hash": config_hash,
                "experiment_hash": experiment_hash,
                "cohort_hash": cohort_hash,
            }
        ),
        manifest_hash=_hash(f"{nonce}:race-manifest"),
    )
    bootstrap = PaperEvaluationService(AsyncMock())  # type: ignore[arg-type]
    bootstrap._find_existing = AsyncMock(return_value=None)  # type: ignore[method-assign]
    bootstrap._persist_evaluation = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda **kwargs: kwargs["verdict"]
    )
    bootstrap._evidence_reader = AsyncMock()
    bootstrap._evidence_reader.load.return_value = race_evidence
    local_verdict = await bootstrap.evaluate(
        validation_id=validation_id,
        idempotency_key=f"race-{nonce}",
        evaluated_at=race_evidence.paper_window.end,
    )
    request_hash = _request_hash(race_evidence)
    barrier = asyncio.Barrier(2)

    async def contender(label: str):
        async with AsyncSessionLocal() as session, session.begin():
            unrelated_hash = _hash(f"{nonce}:unrelated:{label}")
            session.add(
                EvaluationConfig(
                    config_hash=unrelated_hash,
                    schema_id="paper_evaluation_config.v1",
                    formula_version="v1",
                    currency_conversion_policy="none",
                    payload={"label": label},
                )
            )
            await barrier.wait()
            return await PaperEvaluationService(session)._persist_evaluation(
                verdict=local_verdict.model_copy(
                    update={"reason_text": f"persisted candidate {label}"}
                ),
                evidence=race_evidence,
                idempotency_key=f"race-{nonce}",
                request_hash=request_hash,
            )

    first_result, second_result = await asyncio.gather(
        contender("first"), contender("second")
    )
    persisted_race = await db_session.scalar(
        select(EvaluationVerdict).where(
            EvaluationVerdict.epoch_id == epoch_id,
            EvaluationVerdict.idempotency_key == f"race-{nonce}",
        )
    )
    assert persisted_race is not None
    assert (
        first_result.reason_text
        == second_result.reason_text
        == persisted_race.verdict_payload["reason_text"]
    )
    assert (
        await db_session.scalar(
            select(func.count(EvaluationScorecard.id)).where(
                EvaluationScorecard.evaluation_id == persisted_race.evaluation_id
            )
        )
        == 3
    )
    assert (
        await db_session.scalar(
            select(func.count(EvaluationConfig.id)).where(
                EvaluationConfig.config_hash.in_(
                    (
                        _hash(f"{nonce}:unrelated:first"),
                        _hash(f"{nonce}:unrelated:second"),
                    )
                )
            )
        )
        == 2
    )

    incomplete_id = _hash(f"{nonce}:incomplete")
    async with AsyncSessionLocal() as incomplete_session:
        for view_name, currency in (
            ("binance_broker", "USDT"),
            ("alpaca_broker", "USD"),
        ):
            incomplete_session.add(
                EvaluationScorecard(
                    evaluation_id=incomplete_id,
                    epoch_id=epoch_id,
                    assignment_id=assignment_id,
                    config_hash=config_hash,
                    view_name=view_name,
                    currency=currency,
                    experiment_hash=experiment_hash,
                    cohort_hash=cohort_hash,
                    metrics={},
                )
            )
        incomplete_session.add(
            EvaluationVerdict(
                evaluation_id=incomplete_id,
                epoch_id=epoch_id,
                assignment_id=assignment_id,
                config_hash=config_hash,
                idempotency_key=f"incomplete-{nonce}",
                request_hash=_hash(f"{nonce}:incomplete-request"),
                verdict_status="insufficient_evidence",
                verdict_payload={},
                experiment_hash=experiment_hash,
                cohort_hash=cohort_hash,
            )
        )
        with pytest.raises(DBAPIError, match="exactly three scorecards"):
            await incomplete_session.commit()
        await incomplete_session.rollback()

    for suffix, prior_epoch_id in (
        ("self", f"epoch-{nonce}-self"),
        ("dangling", f"epoch-{nonce}-missing"),
    ):
        with pytest.raises(DBAPIError):
            async with db_session.begin_nested():
                db_session.add(
                    EvaluationEpoch(
                        epoch_id=f"epoch-{nonce}-{suffix}",
                        assignment_id=epoch.assignment_id,
                        validation_id=epoch.validation_id,
                        cohort_id=epoch.cohort_id,
                        config_hash=epoch.config_hash,
                        initial_equity=epoch.initial_equity,
                        started_at=epoch.started_at
                        + timedelta(minutes=1 if suffix == "self" else 2),
                        reset_reason="account_reset",
                        prior_epoch_id=prior_epoch_id,
                        experiment_hash=epoch.experiment_hash,
                        cohort_hash=epoch.cohort_hash,
                    )
                )
                await db_session.flush()

    other_cohort = PaperValidationCohort(
        cohort_id=f"other-cohort-{nonce}",
        cohort_hash=_hash(f"{nonce}:other-cohort"),
        venues=["binance", "alpaca"],
        symbols=["BTCUSDT", "ETHUSDT"],
        market="spot",
        leverage="1",
        interval="1m",
        required_lookback=30,
        max_capture_skew_ms=5_000,
        max_ticker_age_ms=5_000,
        capital_notional_usd="100",
        assignment_count=1,
        activated_at=datetime.now(UTC),
    )
    other_assignment = PaperValidationCohortAssignment(
        assignment_id=f"other-assignment-{nonce}",
        cohort_id=other_cohort.cohort_id,
        ordinal=0,
        role="champion",
        validation_id=f"other-validation-{nonce}",
        validation_version=1,
        experiment_id=experiment.experiment_id,
        source_backtest_run_id=run.id,
        strategy_version_id=experiment.strategy_version,
        target_weights={"BTCUSDT": "0.5", "ETHUSDT": "0.5"},
        experiment_hash=experiment.experiment_id,
        strategy_hash=experiment.strategy_hash,
        config_hash=config_hash,
        policy_hash=experiment.policy_hash,
        input_hash=_hash(f"{nonce}:other-input"),
    )
    db_session.add_all((other_cohort, other_assignment))
    await db_session.flush()
    with pytest.raises(DBAPIError, match="fk_evaluation_epoch_prior_lineage"):
        async with db_session.begin_nested():
            db_session.add(
                EvaluationEpoch(
                    epoch_id=f"other-epoch-{nonce}",
                    assignment_id=other_assignment.assignment_id,
                    validation_id=other_assignment.validation_id,
                    cohort_id=other_cohort.cohort_id,
                    config_hash=config_hash,
                    initial_equity=epoch.initial_equity,
                    started_at=epoch.started_at + timedelta(minutes=3),
                    reset_reason="account_reset",
                    prior_epoch_id=epoch.epoch_id,
                    experiment_hash=experiment_hash,
                    cohort_hash=other_cohort.cohort_hash,
                )
            )
            await db_session.flush()

    correct_identity = {
        "config_hash": epoch.config_hash,
        "experiment_hash": epoch.experiment_hash,
        "cohort_hash": epoch.cohort_hash,
    }
    for model, field in (
        (EvaluationScorecard, "config_hash"),
        (EvaluationScorecard, "experiment_hash"),
        (EvaluationScorecard, "cohort_hash"),
        (EvaluationVerdict, "config_hash"),
        (EvaluationVerdict, "experiment_hash"),
        (EvaluationVerdict, "cohort_hash"),
    ):
        identity = {
            **correct_identity,
            field: _hash(f"{nonce}:{model.__name__}:{field}"),
        }
        common = {
            "evaluation_id": _hash(f"{nonce}:{model.__name__}:{field}:evaluation"),
            "epoch_id": epoch.epoch_id,
            "assignment_id": epoch.assignment_id,
            **identity,
        }
        row = (
            EvaluationScorecard(
                **common,
                view_name="binance_broker",
                currency="USDT",
                metrics={},
            )
            if model is EvaluationScorecard
            else EvaluationVerdict(
                **common,
                idempotency_key=f"mismatch-{model.__name__}-{field}-{nonce}",
                request_hash=_hash(f"{nonce}:{model.__name__}:{field}:request"),
                verdict_status="insufficient_evidence",
                verdict_payload={},
            )
        )
        with pytest.raises(DBAPIError, match="epoch_identity"):
            async with db_session.begin_nested():
                db_session.add(row)
                await db_session.flush()

    # --- evaluation_configs ---
    with pytest.raises(DBAPIError, match="append-only"):
        await db_session.execute(
            update(EvaluationConfig)
            .where(EvaluationConfig.id == config_pk)
            .values(formula_version="v2")
        )
        await db_session.commit()
    await db_session.rollback()

    with pytest.raises(DBAPIError, match="append-only"):
        await db_session.execute(
            delete(EvaluationConfig).where(EvaluationConfig.id == config_pk)
        )
        await db_session.commit()
    await db_session.rollback()

    with pytest.raises(DBAPIError, match="append-only"):
        await db_session.execute(
            text("TRUNCATE TABLE research.evaluation_configs CASCADE")
        )
    await db_session.rollback()

    # --- evaluation_epochs ---
    with pytest.raises(DBAPIError, match="append-only"):
        await db_session.execute(
            update(EvaluationEpoch)
            .where(EvaluationEpoch.id == epoch_pk)
            .values(prior_epoch_id="changed")
        )
        await db_session.commit()
    await db_session.rollback()

    with pytest.raises(DBAPIError, match="append-only"):
        await db_session.execute(
            delete(EvaluationEpoch).where(EvaluationEpoch.id == epoch_pk)
        )
        await db_session.commit()
    await db_session.rollback()

    with pytest.raises(DBAPIError, match="append-only"):
        await db_session.execute(
            text("TRUNCATE TABLE research.evaluation_epochs CASCADE")
        )
    await db_session.rollback()

    # --- evaluation_scorecards ---
    with pytest.raises(DBAPIError, match="append-only"):
        await db_session.execute(
            update(EvaluationScorecard)
            .where(EvaluationScorecard.id == scorecard_pk)
            .values(currency="USD")
        )
        await db_session.commit()
    await db_session.rollback()

    with pytest.raises(DBAPIError, match="append-only"):
        await db_session.execute(
            delete(EvaluationScorecard).where(EvaluationScorecard.id == scorecard_pk)
        )
        await db_session.commit()
    await db_session.rollback()

    with pytest.raises(DBAPIError, match="append-only"):
        await db_session.execute(
            text("TRUNCATE TABLE research.evaluation_scorecards CASCADE")
        )
    await db_session.rollback()

    # --- evaluation_verdicts ---
    with pytest.raises(DBAPIError, match="append-only"):
        await db_session.execute(
            update(EvaluationVerdict)
            .where(EvaluationVerdict.id == verdict_pk)
            .values(verdict_status="promotion_eligible")
        )
        await db_session.commit()
    await db_session.rollback()

    with pytest.raises(DBAPIError, match="append-only"):
        await db_session.execute(
            delete(EvaluationVerdict).where(EvaluationVerdict.id == verdict_pk)
        )
        await db_session.commit()
    await db_session.rollback()

    with pytest.raises(DBAPIError, match="append-only"):
        await db_session.execute(
            text("TRUNCATE TABLE research.evaluation_verdicts CASCADE")
        )
    await db_session.rollback()
