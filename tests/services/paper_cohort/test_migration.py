from __future__ import annotations

import asyncio
import hashlib
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import delete, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.config import settings
from app.models.base import Base
from app.models.paper_cohort import (
    PaperValidationCohort,
    PaperValidationCohortAssignment,
)
from app.models.research_backtest import ResearchBacktestRun, ResearchStrategyExperiment
from app.models.rung_reason_vocabulary import RUNG_VOID_REASON_GROUPS
from tests._schema_bootstrap import metadata_tables_without_decision_evidence

pytestmark = pytest.mark.integration

REPO = Path(__file__).resolve().parents[3]
MIGRATION = REPO / "alembic/versions/20260714_rob849_paper_cohort.py"
ROB870_MIGRATION = REPO / "alembic/versions/20260714_rob870_approval_batches.py"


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


def _cohort() -> PaperValidationCohort:
    nonce = uuid4().hex
    return PaperValidationCohort(
        cohort_id=f"cohort-{nonce}",
        cohort_hash=_hash(nonce),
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


def test_migration_descends_from_merged_rob870_and_maintains_single_head() -> None:
    source = MIGRATION.read_text(encoding="utf-8")
    rob870_source = ROB870_MIGRATION.read_text(encoding="utf-8")
    assert 'revision = "20260714_rob849_paper_cohort"' in source
    assert 'down_revision = "20260714_rob870_approval_batches"' in source
    assert 'down_revision = "20260713_rob848_paper_validation"' in rob870_source

    config = Config(str(REPO / "alembic.ini"))
    config.set_main_option("script_location", str(REPO / "alembic"))
    script = ScriptDirectory.from_config(config)
    heads = script.get_heads()
    assert len(heads) == 1
    lineage = {
        revision.revision for revision in script.iterate_revisions(heads[0], "base")
    }
    assert "20260714_rob849_paper_cohort" in lineage


def test_migration_defines_composition_and_immutable_triggers() -> None:
    source = MIGRATION.read_text(encoding="utf-8")
    assert "validate_paper_cohort_composition" in source
    assert "reject_paper_cohort_audit_mutation" in source
    assert "BEFORE UPDATE OR DELETE" in source
    assert "BEFORE TRUNCATE" in source


def test_migration_defines_full_lineage_reservation_fence_and_claim_states() -> None:
    source = MIGRATION.read_text(encoding="utf-8")
    for required in (
        "paper_cohort_target_reservations",
        "paper_cohort_terminal_fences",
        "fk_paper_cohort_decision_assignment_lineage",
        "fk_paper_cohort_decision_snapshot_lineage",
        "fk_paper_cohort_intent_decision_lineage",
        "fk_paper_run_order_link_intent_lineage",
        "fk_paper_cohort_target_reservation_intent_lineage",
        "ck_paper_run_order_link_venue_ledger",
        "ck_paper_cohort_run_claim_state_consistency",
        "ck_paper_cohort_terminal_fence_text_bounds",
        "reconciliation_required",
    ):
        assert required in source


@pytest.mark.asyncio
@pytest.mark.usefixtures("retrospective_action_control_lock")
async def test_real_postgresql_upgrade_downgrade_upgrade_single_head() -> None:
    base_url = make_url(settings.DATABASE_URL)
    if base_url.get_backend_name() != "postgresql":
        pytest.skip("ROB-849 migration acceptance requires PostgreSQL")
    database = f"rob849_migration_{uuid4().hex}"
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
            # hk 6674 publication fields are later than this reconstructed
            # migration boundary; current metadata already contains them.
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
            # hk 4178 objects belong to a later migration, not this boundary.
            await connection.execute(
                text("DROP TABLE review.kis_us_inference_expiry_events")
            )
            await connection.execute(
                text(
                    "ALTER TABLE review.live_order_ledger DROP COLUMN last_reconcile_detail"
                )
            )
            # hk 3800 tables are post-boundary metadata; let their migration create them.
            # hk 5421 table is post-boundary metadata; let its migration create it.
            await connection.execute(text("DROP TABLE review.kiwoom_mock_sleeve_sends"))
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
            # Base metadata represents the current application head. Rebuild
            # the ROB-849 boundary so later migrations are exercised instead
            # of colliding with tables that create_all already materialized.
            for table in (
                "strategy_learning_events",
                "evaluation_scorecards",
                "evaluation_verdicts",
                "evaluation_epochs",
                "evaluation_configs",
            ):
                await connection.execute(text(f"DROP TABLE research.{table}"))
            await connection.execute(
                text("DROP TABLE review.trade_retrospective_action_control")
            )
            await connection.execute(
                text("DROP TABLE review.trade_retrospective_actions")
            )
            # ROB-1109 is later than this reconstructed boundary. Current
            # metadata already contains its restored table, so remove it before
            # upgrading the post-ROB-849 chain.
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
            # hk 5946 futures mock ledgers: later than this boundary too.
            for table in (
                "kis_futures_mock_signal_ledger",
                "kis_futures_mock_order_ledger",
            ):
                await connection.execute(text(f"DROP TABLE review.{table}"))
            # ROB-1286's repricing claim table is likewise later than this
            # boundary and already in Base.metadata, so drop it and let the
            # migration create it.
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
            # hk 6503 KR trading flags table is later than the boundary; create_all
            # built it, so drop it or the migration collides with it.
            await connection.execute(text("DROP TABLE kr_symbol_trading_flags"))
            # hk 6786 tables are migration-owned but are also present in current
            # Base.metadata. Drop their Alembic triggers before the tables so
            # the replay starts from the reconstructed parent schema.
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
            # hk 8200 KOFIA FreeSIS tables are migration-owned and newer than this boundary.
            for table in (
                "kofia_market_funds_daily",
                "kofia_credit_balance_daily",
                "kofia_securities_lending_daily",
            ):
                await connection.execute(text(f"DROP TABLE public.{table}"))
            # hk 7347 KRX short-balance table is migration-owned and newer than this boundary.
            await connection.execute(
                text("DROP TABLE public.kr_krx_short_balance_daily")
            )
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
                "fill_watch_context_outcomes",
            ):
                await connection.execute(text(f"DROP TABLE review.{table}"))
            # Funding advisory is later than this reconstructed boundary. Drop
            # its current-head metadata tables so the additive migrations are
            # exercised by the upgrade chain instead of colliding with create_all.
            for table in (
                "funding_advisory_proposal_links",
                "funding_advisory_deliveries",
                "funding_advisory_revisions",
                "funding_advisories",
                "external_cash_declarations",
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
            # ROB-1470 sleeves are later too: the tag column (its FK goes with
            # it) before the tables it references.
            await connection.execute(
                text("ALTER TABLE review.order_proposals DROP COLUMN sleeve_id")
            )
            # hk 7456 shadow tables are newer than the stamped boundary.
            # Drop their FK chain before the sleeve table.
            for table in (
                "kis_us_day_shadow_children",
                "kis_us_day_shadow_intents",
                "kis_us_day_shadow_mandates",
            ):
                await connection.execute(text(f"DROP TABLE review.{table}"))
            await connection.execute(text("DROP TABLE review.strategy_sleeve_versions"))
            await connection.execute(text("DROP TABLE review.strategy_sleeves"))
            # hk 6154 momentum run-status table is later than the boundary too.
            await connection.execute(text("DROP TABLE invest_momentum_event_runs"))
            # hk 6508 FnGuide tables are later too and already in Base.metadata
            # (children first); the migration adds them back.
            await connection.execute(text("DROP TABLE fnguide_reports"))
            await connection.execute(text("DROP TABLE fnguide_values"))
            await connection.execute(text("DROP TABLE fnguide_snapshots"))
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
            ("stamp", "20260714_rob849_paper_cohort"),
            ("downgrade", "20260713_rob848_paper_validation"),
            ("upgrade", "head"),
            ("downgrade", "20260713_rob848_paper_validation"),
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
        assert f"{expected_head} (head)" in current.stdout

        async with engine.connect() as connection:
            triggers = await connection.scalar(
                text(
                    "SELECT count(*) FROM pg_trigger AS t "
                    "JOIN pg_proc AS p ON p.oid = t.tgfoid "
                    "WHERE p.proname = 'reject_paper_cohort_audit_mutation' "
                    "AND NOT t.tgisinternal"
                )
            )
            assert triggers == 16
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
async def test_cohort_update_delete_and_truncate_are_rejected(
    db_session: AsyncSession,
) -> None:
    row = _cohort()
    nonce = uuid4().hex
    experiment = ResearchStrategyExperiment(
        experiment_id=_hash(f"{nonce}:experiment"),
        strategy_key=f"strategy-{nonce}",
        strategy_version="strategy-v1",
        strategy_hash=_hash(f"{nonce}:strategy"),
        code_hash=_hash(f"{nonce}:code"),
        params_hash=_hash(f"{nonce}:params"),
        dataset_manifest_hash=_hash(f"{nonce}:dataset"),
        universe_hash=_hash(f"{nonce}:universe"),
        pit_hash=_hash(f"{nonce}:pit"),
        frozen_config_hash=_hash(f"{nonce}:config"),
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
    db_session.add(row)
    db_session.add(
        PaperValidationCohortAssignment(
            assignment_id=f"assignment-{nonce}",
            cohort_id=row.cohort_id,
            ordinal=0,
            role="champion",
            validation_id=f"validation-{nonce}",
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
    cohort_pk = row.id
    cohort_id = row.cohort_id
    await db_session.commit()

    with pytest.raises(DBAPIError, match="append-only"):
        await db_session.execute(
            update(PaperValidationCohort)
            .where(PaperValidationCohort.id == cohort_pk)
            .values(required_lookback=31)
        )
        await db_session.commit()
    await db_session.rollback()

    with pytest.raises(DBAPIError, match="append-only"):
        await db_session.execute(
            delete(PaperValidationCohort).where(PaperValidationCohort.id == cohort_pk)
        )
        await db_session.commit()
    await db_session.rollback()

    with pytest.raises(DBAPIError, match="append-only"):
        await db_session.execute(
            text("TRUNCATE TABLE research.paper_validation_cohorts CASCADE")
        )
    await db_session.rollback()

    challenger = ResearchStrategyExperiment(
        experiment_id=_hash(f"{nonce}:challenger-experiment"),
        strategy_key=f"challenger-{nonce}",
        strategy_version="strategy-v1",
        strategy_hash=_hash(f"{nonce}:challenger-strategy"),
        code_hash=_hash(f"{nonce}:challenger-code"),
        params_hash=_hash(f"{nonce}:challenger-params"),
        dataset_manifest_hash=_hash(f"{nonce}:challenger-dataset"),
        universe_hash=_hash(f"{nonce}:challenger-universe"),
        pit_hash=_hash(f"{nonce}:challenger-pit"),
        frozen_config_hash=_hash(f"{nonce}:challenger-config"),
        policy_hash=_hash(f"{nonce}:challenger-policy"),
        benchmark_hash=_hash(f"{nonce}:challenger-benchmark"),
        cost_hash=_hash(f"{nonce}:challenger-cost"),
        mdd_hash=_hash(f"{nonce}:challenger-mdd"),
        manifest={},
    )
    db_session.add(challenger)
    await db_session.flush()
    challenger_run = ResearchBacktestRun(
        run_id=f"challenger-run-{nonce}",
        strategy_name=challenger.strategy_key,
        strategy_version=challenger.strategy_version,
        exchange="binance",
        market="spot",
        timeframe="1m",
        runner="pytest",
        total_trades=1,
        profit_factor="1",
        max_drawdown="0",
        strategy_experiment_id=challenger.id,
        trial_index=1,
        trial_status="completed",
        trial_idempotency_key=f"challenger-trial-{nonce}",
    )
    db_session.add(challenger_run)
    await db_session.flush()
    db_session.add(
        PaperValidationCohortAssignment(
            assignment_id=f"challenger-assignment-{nonce}",
            cohort_id=cohort_id,
            ordinal=1,
            role="challenger",
            validation_id=f"challenger-validation-{nonce}",
            validation_version=1,
            experiment_id=challenger.experiment_id,
            source_backtest_run_id=challenger_run.id,
            strategy_version_id=challenger.strategy_version,
            target_weights={"BTCUSDT": "0.5", "ETHUSDT": "0.5"},
            experiment_hash=challenger.experiment_id,
            strategy_hash=challenger.strategy_hash,
            config_hash=challenger.frozen_config_hash,
            policy_hash=challenger.policy_hash,
            input_hash=_hash(f"{nonce}:challenger-input"),
        )
    )
    with pytest.raises(DBAPIError, match="requires exactly one champion"):
        await db_session.commit()
    await db_session.rollback()
