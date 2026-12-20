"""Single source of truth for the pytest test-schema DDL (ROB-723).

Unifies the DDL that previously lived (duplicated) inside the ``db_session``
fixture (tests/conftest.py) and the ``session`` fixture
(tests/_investment_reports_helpers.py). Run exactly once per test DB by the
``_bootstrap_test_schema`` barrier in conftest, so no schema DDL ever overlaps
a concurrent xdist worker's test body.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable

from sqlalchemy import text

from app.models.rung_reason_vocabulary import RUNG_VOID_REASON_GROUPS, sql_in_list

# Bump when adding an ORM table that has NO mirrored ALTER string below, so the
# content hash changes and a persistent local DB re-bootstraps once. Adding a
# mirrored ALTER already changes the hash automatically.
#
# v5 (ROB-816): review.order_proposals / review.order_proposal_rungs (Task 4)
# have no mirrored ALTER string below — they rely solely on
# Base.metadata.create_all. Persistent local test DBs bootstrapped before
# Task 4 landed never got these tables until this bump forces one re-run.
# v6 (ROB-846): research.strategy_experiments / research.backtest_runs
# append-only immutability triggers are non-ORM DDL and are mirrored below.
# v7 (ROB-846 review): trigger now blocks legacy->trial UPDATE conversion, plus
# trial all-or-none + promotion identity-complete CHECK constraints (NOT VALID).
# v8 (ROB-859): trade_forecasts accepts the unscored closed_no_claim status.
# v9 (ROB-844): binance_demo_order_ledger partial-unique indexes
# (uq_binance_demo_ledger_open_root / _broker_ack) mirrored in _DDL_STATEMENTS.
# v10 (ROB-844 review): broker-ack identity adds instrument_id. Persistent test
# DBs may already have the same named 3-column index, so a shape-aware refresher
# replaces only a mismatched definition before CREATE IF NOT EXISTS.
# v11 (ROB-866): review.toss_manual_activity_alerts (new ORM table) — create_all
# builds it; bump forces a persistent local DB to re-bootstrap once.
# v15 (ROB-849): paper cohort immutable/composition triggers.
# v16 (ROB-849 review): sealed assignment_count for immutable membership.
# v17 (ROB-849 review): rebuild the unshipped cohort test schema with full
# lineage, terminal fences, target reservations, and explicit claim states.
# v18 (ROB-849 review): enforce terminal-fence audit text bounds at the DB edge.
# v19 (ROB-849 review): treat every PostgreSQL whitespace class as blank.
# v20 (ROB-849 + ROB-870): include the approval-batch ORM tables merged after
# the cohort branch and force one combined create_all/bootstrap pass.
# v21 (ROB-878): review.trade_retrospective_actions (new ORM table via
# create_all) + review.trade_retrospective_action_control (singleton) +
# write-fence trigger function + shadow control row mirrored below.
# v22 (ROB-878 review): mirror the action UUID database default and fail-closed
# control-row fence in persistent test databases.
# v23 (ROB-878 review): align status_source with the bounded VARCHAR(32)
# design contract in persistent test databases.
# v24 (ROB-850): paper-evaluation immutable triggers
# (research.reject_evaluation_mutation) for the four new evaluation tables.
# The ORM tables are built by create_all; the trigger functions are non-ORM DDL
# mirrored here.
# v25 (ROB-920): update alpaca_paper_order_ledger check constraint to include canceled state.
# v26 (ROB-954): add the dedicated terminal transition timestamp + scan index.
# v27 (ROB-1023): widen research.backtest_runs.runner to preserve the exact
# production execution-lineage label.
# v28: durable Telegram approval-dispatch summary columns + attempt ledger.
# v29: immutable approval publication bindings and frozen batch snapshots.
# v30: persistent-schema typed dispatch/card constraints and attempt nullability.
# v31: Alpaca paper lab account_mode CHECK expansions.
# v32 (ROB-1103): nullable direct-watch source links + future-write FKs.
# v33 (ROB-1115): strategy_learning_events ORM table + append-only triggers.
# v34 (ROB-1036): review.sample_eligibility_decisions /
# invalid_sample_cleanup_bindings / invalid_sample_cleanup_lifecycle_events ORM
# tables (create_all) + their append-only triggers mirrored below.
# v35: review.kis_mock_signal_ledger (new ORM table via create_all). No
# mirrored ALTER — the table is created wholesale; the bump only forces a
# persistent local test DB to re-bootstrap once.
# v36: web loss-cut approval events/scopes are new ORM tables. The production
# migration is deliberately not run by tests; create_all owns the test copy.
# v37 (ROB-1292): review.external_cash_declarations append-only + correction
# scope triggers (non-ORM DDL; table itself comes from create_all).
# v38 (ROB-1283): review.trade_forecasts.decision_bucket (nullable Text + CHECK
# + index). create_all builds it on a fresh DB; this bump forces a persistent
# local test DB to re-bootstrap once so the column exists there too.
# v39 (W5 R36): review.telegram_callback_inbox and
# review.telegram_callback_recovery_cursor are new ORM tables.
# Base.metadata.create_all owns both test copies; neither has a mirrored ALTER in
# _DDL_STATEMENTS, so this bump forces one rebuild of an already-v38 persistent
# local test database.
# v40: review.screener_pick_log (new ORM table via create_all) + append-only
# trigger. Production applies alembic/versions/20260823_screener_pick_log.py
# separately; tests never auto-run that migration.
# v41 (ROB-s257 E-2): nullable rung void-reason group + closed CHECK.
# v42 (ROB-1331): review.buy_gate_ab_collection_epoch ORM table + immutable
# UPDATE/DELETE/TRUNCATE triggers. The production migration seeds the marker;
# create_all test schemas leave it empty so tests can transact a canonical row.
# v43 (ROB-1338): review.kiwoom_coordination_lifecycle is a new ORM table.
# Production uses its additive migration; test schemas use create_all.
# v44 (ROB-1340): append-only authority start/terminal evidence tables and
# UPDATE/DELETE/TRUNCATE rejection triggers.
# v45 (ROB-1351): append-only ROB-1301 termination, ROB-1351 v2 registration,
# and intentionally-empty future v2 epoch tables (all ORM tables via
# create_all), plus their mutation-rejection triggers.
# v46 (ROB-691): review.toss_live_order_ledger expired_at column + 'expired'
# status CHECK widening, mirrored in _DDL_STATEMENTS; the bump forces one
# re-bootstrap of persistent local test DBs.
# v47 (ROB-728): review.protected_positions ORM tables plus the immutable
# protected_position_revisions trigger used by the test-only PostgreSQL schema.
# v48 (Task 881): include distinct KIS mock expired lifecycle state.
# v49 (#884): review.screener_pick_log gains the nullable A-record columns
# (collection_version/admission/admission_reason/selection_seq/source_status/
# data_asof/fetched_at/raw_row/gate_features/call_context) via create_all; the
# production additive migration is 20260928_884_fanout_a_record.
# v50 (#925): krx_after_market_eligibility (operator-imported KRX after-market
# list) via create_all; the production additive migration is
# 20260929_925_krx_after_market.
# v51 (Task 847): review.binance_h5_signals/binance_h5_intents/
# binance_h5_lane_state/binance_h5_opportunities/binance_h5_nav_samples ORM
# tables via create_all (no trigger DDL); the production additive migration is
# 20260928_task847_h5_state. The bump forces one re-bootstrap of persistent
# local test DBs.
# v52 (#1120): review.quotes_trigger_firings / review.ladder_touch_events
# (new ORM tables via create_all) + append-only triggers mirrored below;
# the production additive migration is 20260930_rob1120_quotes.
# v53 (#1175): review.execution_ledger quarantine columns + CHECKs + permanence
# trigger (ADD COLUMN IF NOT EXISTS mirrored below so a persistent test DB whose
# execution_ledger predates the columns is widened), plus the append-only
# review.execution_ledger_quarantine_events audit table (create_all) and its
# rejection triggers; the production migration is 20261001_t1175_ledger_quar.
# v54 (#1175 r2): audit rows carry the idempotency key (create_all) and a BEFORE
# INSERT trigger re-quarantines a KIS websocket row re-inserted with a
# tombstoned key.
# v55 (#1175 r3): the re-quarantine trigger also requires the new row's own
# frame to be an H0STCNI0 accept notice (CNTG_YN=1).
# v56 (#1175 r4): the tombstone and its audit key columns are gone; a
# quarantined row is terminal (any UPDATE or DELETE refused, TRUNCATE refused
# while one exists).
# v57 (#1250): append-only review.kis_mock_inference_expiry_events audit table
# (create_all) and its rejection triggers; the production migration is
# 20261005_t1250_kismock_inf.
# v58 (#1250 r2): close<->audit coupling — BEFORE INSERT audit trigger requires
# the same-batch closed ledger row; deferred constraint trigger on
# review.kis_mock_order_ledger requires the audit row at COMMIT.
# v59 (#1250 r3): COMMIT-time fill gate + four-row batch check in the deferred
# trigger (helper review.kis_mock_q46_detail_has_fill) and a BEFORE UPDATE OR
# DELETE guard that makes a closed (marked) row terminal.
# v60 (#1250 r4): the COMMIT-time fill gate derives the accept instant from the
# ledger row (trade_date KST date + order_time) and refuses a detail accept_at
# that differs; trade_date/order_time may not change in the close UPDATE.
# v61 (ROB-1378): the COMMIT-time fill gate takes the Q-46 fill-gate advisory
# key exclusively (and refuses a non-READ COMMITTED close); kis/mock fill
# writers on review.execution_ledger / review.kis_mock_order_ledger take it
# shared via review.kis_mock_q46_fill_writer_lock(). The production migration is
# 20261016_rob1378_q46_lock.
# v62 (ROB-1378 r1): the kis_mock_order_ledger writer lock trigger has no WHEN
# (no user-defined function on the ordinary write path under the #789 Stage 4
# function ACLs); it fires on every INSERT/UPDATE.
# v63 (ROB-1470): review.strategy_sleeves / review.strategy_sleeve_versions
# (new ORM tables via create_all), the nullable review.order_proposals.sleeve_id
# column (ADD COLUMN IF NOT EXISTS for a persistent test DB) and the guard
# triggers, loaded from the production migration 20261102_rob1470_sleeves so the
# DB tests run its exact DDL.
# v64 (ROB-1460): review.lot_exit_plans and review.mechanical_loss_cut_decisions
# are new ORM tables. The production migration is 20261102_rob1460_exit_plans.
# v65 (hk 2690): the position baseline uses separate Core metadata.
# v69 (hk 4703): review.kiwoom_mock_order_ledger / kiwoom_mock_signal_ledger
# are new ORM tables (create_all); order_proposals.account_mode is refreshed
# to admit 'kiwoom_mock' on persistent test DBs (see the helper below).
# v70 (hk 4702): review.binance_trend_signals / binance_trend_intents (new ORM
# tables via create_all) and their guard triggers, loaded from the production
# migration 20261114_hk4702_trend_state so the DB tests run its exact DDL.
# v71 (hk 4734): review.execution_ledger.broker and
# review.execution_ledger_reconcile_runs.broker admit 'kiwoom' (additive
# migration 20261115_hk4734_kiwoom_broker). The mirror below widens a persistent
# test DB whose execution_ledger predates the change.
# v73 (hk 5637): review.strategy_sleeves account/market CHECK gains
# kiwoom_mock/equity_kr; create_all never alters an existing table's CHECK, so
# the production migration's idempotent DROP/ADD is mirrored below.
# v76 (hk 5648): review.mandate_plan_batches / mandate_plan_batch_members (two new
# ORM tables via create_all), the nullable verified-answer column on
# review.mandate_plan_events (ADD COLUMN IF NOT EXISTS + FK + CHECK for a persistent
# test DB) and the batch/card/answer guard triggers plus the events index, loaded from
# the production migration 20261120_hk5648_mandate_batches.
# v72 (hk 5528): review.mandate_* (nine new ORM tables via create_all), the
# nullable review.order_proposals.mandate_plan_id / mandate_tranche_index columns
# (ADD COLUMN IF NOT EXISTS for a persistent test DB) and the guard triggers,
# loaded from the production migration 20261120_hk5528_mandate so the DB tests run
# its exact DDL.
# v74 (hk 5441): review.execution_mandates / execution_mandate_revocations /
# execution_operator_exits / execution_exit_handoffs / execution_account_control
# / execution_child_order_evidence (new ORM tables), the v2 columns on
# review.execution_intents, execution_child_requests.quantity_decimal,
# strategy_sleeves.execution_path, order_proposals.exit_handoff_id, and the
# guard triggers, all loaded from the production migration
# 20261120_hk5441_upbit_gw so the DB tests run its exact DDL. The two journal
# triggers of 20261101 are installed here too: production has them, a database
# built from the models did not.
# v75 (hk 5651): review.mandate_basket_authority / review.mandate_cap_mutex (two ORM
# tables via create_all) and the three guard triggers incl. the automatic-fence
# profile guard, loaded from the production migration 20261120_hk5651_mandate_fence.
# v77 (hk 5946): review.kis_futures_mock_order_ledger / kis_futures_mock_signal_ledger
# are new ORM tables (create_all builds them with their CHECK/UNIQUE; no mirrored
# ALTER needed). Production migration: 20261121_hk5946_futures_mock.
# v78 (hk 6154): public.invest_momentum_event_runs is a new ORM table (create_all
# builds it with its CHECK/UNIQUE; no mirrored ALTER needed). Production migration:
# 20261124_hk6154_momentum_runs.
# v79 (hk 6508): public.fnguide_snapshots / fnguide_values / fnguide_reports are new ORM
# tables (create_all builds them with their UNIQUE/CHECK constraints; no mirrored ALTER
# needed). Production migration: 20261125_hk6508_fnguide.
# v80 (hk 6513): public.market_event_revisions is a new ORM table (create_all) and
# market_events gains five columns — the columns ARE mirrored as ALTERs below, the
# append-only triggers are mirrored DDL. Production migration:
# 20261125_hk6513_benzinga.
# v81 (hk 6991): review.execution_intents gains the v3 plan-binding columns (ADD
# COLUMN IF NOT EXISTS for a persistent test DB), the v3 CHECK swaps, and the
# journal guard that admits not_sent for v3, loaded from the production
# migration 20261127_hk6991_intent_v3. It must run after the hk 5441 guard.
# v82 (hk 7119): review.execution_account_control gains four accounts seeded
# GLOBAL_FREEZE, the DAILY_LOSS_FREEZE mode and the system-writer UPDATE guard,
# loaded from the production migration 20261128_hk7119_loss_freeze.
# v83 (hk 7095): first_received_at on the three daily candle tables, their
# append-only revision tables and guards, loaded from the production migration
# 20261129_hk7095_daily_rcpt.
# v84 (hk 7347): insert-only trigger guard for kr_krx_short_balance_daily, loaded
# from the production migration 20261129_hk7347_krx_short_bal.
# v85 (hk 7369): insert-only trigger guard for review.binance_usdm_income, loaded
# from the production migration 20261129_hk7369_usdm_income.
# v86 (hk 7456): v4 KIS US day shadow journal guards and frozen account seed.
# v87 (hk 8004): review.execution_intents gains the level plan binding columns
# (ADD COLUMN IF NOT EXISTS for a persistent test DB) and the two replaced v3
# CHECKs, loaded from the production migration 20261202_hk8004_level_intent.
# It must run after the hk 6991 v3 CHECKs it replaces.
# v88 (hk 8063): review.execution_intents gains the level plan reduce columns
# (leg, delivery) and the two v3 CHECKs are replaced again, loaded from the
# production migration 20261202_hk8063_reduce_intent. It must run after the
# hk 8004 CHECKs it replaces.
# v89 (hk 8219): admit KIS live level-plan intents and their proven-unsent
# reasons using the production migration after the earlier v3 checks and guard.
# v90 (hk 8730): append-only guard function and triggers of the financial data tables,
# taken from the production migration 20261211_hk8730_fin_data (the tables come from
# create_all).
# v92 (hk 8730 review): the migration also guards financial_statement_confirmations
# (a new ORM table via create_all) and collection_observations gained
# source_snapshot_id (ADD COLUMN IF NOT EXISTS mirrored for a persistent test DB); the
# bump re-runs the bootstrap once on persistent test DBs.
# v93 (hk 9058): install the snapshot-date horizon trigger from the production
# migration for database behavior tests.
# v94 (hk 9519): review.mock_strategy_orders.updated_at ORM column; production
# migration 20261221_hk9519_journal_ts; mirrored ALTER below for persistent test DBs.
SCHEMA_BOOTSTRAP_VERSION = 94

# ---- constraints + enums (moved verbatim from conftest.py) ----
MARKET_VALUATION_SOURCE_CHECK_NAME = "ck_market_valuation_snapshots_source"
MARKET_VALUATION_SOURCE_MODEL_CHECK_NAME = (
    "ck_market_valuation_snapshots_ck_market_valuation_snapshots_source"
)
MARKET_VALUATION_SOURCE_VALUES = ("naver_finance", "yahoo", "toss_openapi")

SNAPSHOT_KIND_CHECK_NAME = "ck_investment_snapshots_snapshot_kind"
SNAPSHOT_KIND_MODEL_CHECK_NAME = (
    "ck_investment_snapshots_ck_investment_snapshots_snapshot_kind"
)
SNAPSHOT_KIND_CHECK_NAMES = (SNAPSHOT_KIND_MODEL_CHECK_NAME, SNAPSHOT_KIND_CHECK_NAME)
SNAPSHOT_KIND_VALUES = (
    "portfolio",
    "market",
    "news",
    "symbol",
    "candidate_universe",
    "browser_probe",
    "invest_page",
    "journal",
    "watch_context",
    "naver_remote_debug",
    "toss_remote_debug",
    "llm_input_frozen",
    "pending_orders",
    "validated_run_card",
    "kr_market_ranking",
    "investor_flow",
)

TRADE_FORECAST_STATUS_CHECK_NAME = "ck_trade_forecasts_status"
TRADE_FORECAST_STATUS_MODEL_CHECK_NAME = "ck_trade_forecasts_ck_trade_forecasts_status"
TRADE_FORECAST_STATUS_CHECK_NAMES = (
    TRADE_FORECAST_STATUS_MODEL_CHECK_NAME,
    TRADE_FORECAST_STATUS_CHECK_NAME,
)
TRADE_FORECAST_STATUS_VALUES = ("open", "closed", "closed_no_claim")


def _quote_ident(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _check_constraint_sql(column_name: str, values: tuple[str, ...]) -> str:
    values_sql = ",".join(f"'{value}'" for value in values)
    return f"CHECK ({column_name} IN ({values_sql}))"


_APPROVAL_DISPATCH_STATES = (
    "pending",
    "sent_current",
    "sent_superseded",
    "failed",
    "partial_failed",
    "failed_superseded",
)
_APPROVAL_PROPOSAL_CARD_KINDS = (
    "manual",
    "reconfirm",
    "auto_veto",
    "loss_cut_confirmation",
)
_APPROVAL_CHANNELS = ("telegram", "web")
_APPROVAL_ATTEMPT_NOT_NULL_COLUMNS = frozenset(
    {
        "attempt_id",
        "proposal_pk",
        "state",
        "attempted_at",
        "payload_chars",
        "context_message_count",
        "card_kind",
        "channel",
        "membership_revision",
        "membership_digest",
        "created_at",
        "updated_at",
    }
)
_APPROVAL_REQUIRED_CHECKS = {
    (
        "order_proposals",
        "order_proposals_approval_dispatch_state",
    ): ("approval_dispatch_state", frozenset(_APPROVAL_DISPATCH_STATES), True),
    (
        "order_proposals",
        "order_proposals_approval_dispatch_card_kind",
    ): (
        "approval_dispatch_card_kind",
        frozenset(_APPROVAL_PROPOSAL_CARD_KINDS),
        True,
    ),
    (
        "order_proposal_approval_dispatch_attempts",
        "order_proposal_approval_dispatch_attempt_state",
    ): ("state", frozenset(_APPROVAL_DISPATCH_STATES), False),
    (
        "order_proposal_approval_dispatch_attempts",
        "order_proposal_approval_dispatch_attempt_card_kind",
    ): ("card_kind", frozenset(_APPROVAL_PROPOSAL_CARD_KINDS), False),
    (
        "order_proposals",
        "order_proposals_approval_dispatch_channel",
    ): ("approval_dispatch_channel", frozenset(_APPROVAL_CHANNELS), True),
    (
        "order_proposals",
        "order_proposals_approved_by_channel",
    ): ("approved_by_channel", frozenset(_APPROVAL_CHANNELS), True),
    (
        "order_proposal_approval_dispatch_attempts",
        "order_proposal_approval_dispatch_attempt_channel",
    ): ("channel", frozenset(_APPROVAL_CHANNELS), False),
    (
        "order_proposal_approval_batches",
        "order_proposal_approval_batches_dispatch_state",
    ): ("approval_dispatch_state", frozenset(_APPROVAL_DISPATCH_STATES), True),
}


def _approval_dispatch_catalog_errors(
    *,
    columns: Iterable[tuple[str, str, str]],
    constraints: Iterable[tuple[str, str, str]],
) -> list[str]:
    """Return persistent-schema drift from the final typed dispatch contract."""
    column_nullability = {
        (table_name, column_name): is_nullable.upper()
        for table_name, column_name, is_nullable in columns
    }
    errors = [
        f"nullable_attempt_binding:{column}"
        for column in sorted(_APPROVAL_ATTEMPT_NOT_NULL_COLUMNS)
        if column_nullability.get(("order_proposal_approval_dispatch_attempts", column))
        != "NO"
    ]

    definitions = {
        (table_name, constraint_name): definition
        for table_name, constraint_name, definition in constraints
    }
    for key, (
        column,
        allowed_values,
        nullable_allowed,
    ) in _APPROVAL_REQUIRED_CHECKS.items():
        definition = definitions.get(key)
        if definition is None:
            errors.append(f"missing_check:{key[0]}.{key[1]}")
            continue
        normalized = " ".join(definition.lower().split())
        actual_values = frozenset(re.findall(r"'([^']+)'", normalized))
        if column not in normalized or actual_values != allowed_values:
            errors.append(f"invalid_check:{key[0]}.{key[1]}")
            continue
        has_null_allowance = f"{column} is null" in normalized
        if has_null_allowance is not nullable_allowed:
            errors.append(f"invalid_null_contract:{key[0]}.{key[1]}")
    return errors


def _constraint_definitions_need_refresh(
    definitions: Iterable[str | None],
    required_values: tuple[str, ...],
) -> bool:
    definitions = list(definitions)
    if not definitions:
        return True
    return any(
        not all(value in (definition or "") for value in required_values)
        for definition in definitions
    )


ROB844_ACK_INDEX_REFRESH_DDL = (
    "DO $rob844_ack$ DECLARE current_columns text[]; "
    "current_is_unique boolean; current_predicate text; BEGIN "
    "IF to_regclass('uq_binance_demo_ledger_broker_ack') IS NOT NULL THEN "
    "SELECT array_agg(attribute.attname ORDER BY key.ordinality), "
    "index_meta.indisunique, "
    "pg_get_expr(index_meta.indpred, index_meta.indrelid) "
    "INTO current_columns, current_is_unique, current_predicate "
    "FROM pg_index index_meta "
    "JOIN pg_class index_class ON index_class.oid = index_meta.indexrelid "
    "CROSS JOIN LATERAL unnest(index_meta.indkey) WITH ORDINALITY "
    "AS key(attnum, ordinality) "
    "JOIN pg_attribute attribute "
    "ON attribute.attrelid = index_meta.indrelid "
    "AND attribute.attnum = key.attnum "
    "WHERE index_class.oid = "
    "to_regclass('uq_binance_demo_ledger_broker_ack') "
    "GROUP BY index_meta.indisunique, index_meta.indpred, index_meta.indrelid; "
    "IF current_columns IS DISTINCT FROM "
    "ARRAY['product','venue_host','instrument_id','broker_order_id']::text[] "
    "OR current_is_unique IS DISTINCT FROM true "
    "OR regexp_replace(lower(coalesce(current_predicate, '')), "
    "'[^a-z0-9_]', '', 'g') <> 'broker_order_idisnotnull' "
    "THEN DROP INDEX uq_binance_demo_ledger_broker_ack; END IF; "
    "END IF; END $rob844_ack$"
)
ROB844_ACK_INDEX_CREATE_DDL = (
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_binance_demo_ledger_broker_ack "
    "ON binance_demo_order_ledger "
    "(product, venue_host, instrument_id, broker_order_id) "
    "WHERE broker_order_id IS NOT NULL"
)


async def _ensure_market_valuation_source_constraint(conn) -> None:
    constraints = await conn.execute(
        text(
            "SELECT conname, pg_get_constraintdef(oid) AS definition "
            "FROM pg_constraint "
            "WHERE conrelid = 'market_valuation_snapshots'::regclass "
            "AND pg_get_constraintdef(oid) LIKE '%source%' "
            "AND contype = 'c'"
        )
    )
    rows = list(constraints)
    if not _constraint_definitions_need_refresh(
        [row[1] for row in rows],
        MARKET_VALUATION_SOURCE_VALUES,
    ):
        return

    for name, _definition in rows:
        await conn.execute(
            text(
                "ALTER TABLE market_valuation_snapshots "
                f"DROP CONSTRAINT IF EXISTS {_quote_ident(name)}"
            )
        )
    await conn.execute(
        text(
            "ALTER TABLE market_valuation_snapshots "
            f"ADD CONSTRAINT {MARKET_VALUATION_SOURCE_CHECK_NAME} "
            f"{_check_constraint_sql('source', MARKET_VALUATION_SOURCE_VALUES)}"
        )
    )


async def _ensure_investment_snapshot_kind_constraint(conn) -> None:
    names_sql = ",".join(f"'{name}'" for name in SNAPSHOT_KIND_CHECK_NAMES)
    constraints = await conn.execute(
        text(
            "SELECT conname, pg_get_constraintdef(oid) AS definition "
            "FROM pg_constraint "
            "WHERE conrelid = 'review.investment_snapshots'::regclass "
            f"AND conname IN ({names_sql}) "
            "AND contype = 'c'"
        )
    )
    rows = list(constraints)
    if not _constraint_definitions_need_refresh(
        [row[1] for row in rows],
        SNAPSHOT_KIND_VALUES,
    ):
        return

    for name in SNAPSHOT_KIND_CHECK_NAMES:
        await conn.execute(
            text(
                "ALTER TABLE review.investment_snapshots "
                f"DROP CONSTRAINT IF EXISTS {_quote_ident(name)}"
            )
        )
    await conn.execute(
        text(
            "ALTER TABLE review.investment_snapshots "
            f"ADD CONSTRAINT {SNAPSHOT_KIND_CHECK_NAME} "
            f"{_check_constraint_sql('snapshot_kind', SNAPSHOT_KIND_VALUES)}"
        )
    )


async def _ensure_trade_forecast_status_constraint(conn) -> None:
    names_sql = ",".join(f"'{name}'" for name in TRADE_FORECAST_STATUS_CHECK_NAMES)
    constraints = await conn.execute(
        text(
            "SELECT conname, pg_get_constraintdef(oid) AS definition "
            "FROM pg_constraint "
            "WHERE conrelid = 'review.trade_forecasts'::regclass "
            f"AND conname IN ({names_sql}) "
            "AND contype = 'c'"
        )
    )
    rows = list(constraints)
    if not _constraint_definitions_need_refresh(
        [row[1] for row in rows],
        TRADE_FORECAST_STATUS_VALUES,
    ):
        return

    for name in TRADE_FORECAST_STATUS_CHECK_NAMES:
        await conn.execute(
            text(
                "ALTER TABLE review.trade_forecasts "
                f"DROP CONSTRAINT IF EXISTS {_quote_ident(name)}"
            )
        )
    await conn.execute(
        text(
            "ALTER TABLE review.trade_forecasts "
            f"ADD CONSTRAINT {TRADE_FORECAST_STATUS_CHECK_NAME} "
            f"{_check_constraint_sql('status', TRADE_FORECAST_STATUS_VALUES)}"
        )
    )


# --------------------------------------------------------------------------- #
# Idempotent, unconditional DDL — UNION of the two original fixtures.        #
# Every statement here is safe to run on both a fresh and a persistent DB.    #
# Conditional "ALTER only when genuinely missing" probes live as code in      #
# apply_test_schema() (they need a catalog probe so an unconditional form     #
# would force an AccessExclusive lock on hot tables).                         #
# --------------------------------------------------------------------------- #
_PAPER_COHORT_AUDIT_TABLES = (
    "paper_validation_cohorts",
    "paper_validation_cohort_assignments",
    "canonical_market_snapshots",
    "paper_cohort_decisions",
    "paper_cohort_venue_intents",
    "paper_run_order_links",
    "paper_cohort_target_reservations",
    "paper_cohort_terminal_fences",
)

_PAPER_EVALUATION_AUDIT_TABLES = (
    "evaluation_configs",
    "evaluation_epochs",
    "evaluation_scorecards",
    "evaluation_verdicts",
)

_PAPER_COHORT_REBUILD_ORDER = (
    "paper_cohort_target_reservations",
    "paper_cohort_terminal_fences",
    "paper_run_order_links",
    "paper_cohort_run_claims",
    "paper_cohort_venue_intents",
    "paper_cohort_decisions",
    "canonical_market_snapshots",
    "paper_validation_cohort_assignments",
    "paper_validation_cohorts",
)


async def _rebuild_legacy_paper_cohort_schema(conn) -> None:
    """Recreate only the unshipped ROB-849 test tables when their shape is stale."""

    intent_exists = await conn.scalar(
        text("SELECT to_regclass('research.paper_cohort_venue_intents') IS NOT NULL")
    )
    if not intent_exists:
        return
    expected_columns = {
        ("paper_cohort_venue_intents", "round_decision_id"),
        ("paper_run_order_links", "intent_id"),
        ("paper_cohort_run_claims", "claim_status"),
    }
    present = {
        (row.table_name, row.column_name)
        for row in (
            await conn.execute(
                text(
                    "SELECT table_name, column_name FROM information_schema.columns "
                    "WHERE table_schema = 'research' AND "
                    "(table_name, column_name) IN "
                    "(('paper_cohort_venue_intents','round_decision_id'),"
                    "('paper_run_order_links','intent_id'),"
                    "('paper_cohort_run_claims','claim_status'))"
                )
            )
        )
    }
    fence_text_bounds_definition = await conn.scalar(
        text(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conname = 'ck_paper_cohort_terminal_fence_text_bounds' "
            "AND conrelid = "
            "to_regclass('research.paper_cohort_terminal_fences')"
        )
    )
    if (
        expected_columns <= present
        and fence_text_bounds_definition
        and "[:space:]" in fence_text_bounds_definition
    ):
        return
    for table in _PAPER_COHORT_REBUILD_ORDER:
        await conn.execute(text(f"DROP TABLE IF EXISTS research.{table} CASCADE"))


async def _rebuild_legacy_paper_evaluation_schema(conn) -> None:
    """Recreate the unshipped ROB-850 tables when their identity shape is stale."""
    verdict_exists = await conn.scalar(
        text("SELECT to_regclass('research.evaluation_verdicts') IS NOT NULL")
    )
    if not verdict_exists:
        return
    present = {
        (row.table_name, row.column_name)
        for row in (
            await conn.execute(
                text(
                    "SELECT table_name, column_name FROM information_schema.columns "
                    "WHERE table_schema = 'research' AND "
                    "(table_name, column_name) IN "
                    "(('evaluation_epochs','assignment_id'),"
                    "('evaluation_epochs','validation_id'),"
                    "('evaluation_scorecards','evaluation_id'),"
                    "('evaluation_verdicts','evaluation_id'))"
                )
            )
        )
    }
    expected = {
        ("evaluation_epochs", "assignment_id"),
        ("evaluation_epochs", "validation_id"),
        ("evaluation_scorecards", "evaluation_id"),
        ("evaluation_verdicts", "evaluation_id"),
    }
    required_constraints = await conn.scalar(
        text(
            "SELECT count(DISTINCT conname) FROM pg_constraint WHERE conname IN ("
            "'fk_evaluation_epoch_assignment_identity',"
            "'uq_evaluation_epoch_id',"
            "'uq_evaluation_verdict_full_identity',"
            "'fk_evaluation_scorecard_verdict_identity')"
        )
    )
    if expected <= present and required_constraints == 4:
        return
    for table in reversed(_PAPER_EVALUATION_AUDIT_TABLES):
        await conn.execute(text(f"DROP TABLE IF EXISTS research.{table} CASCADE"))


async def _ensure_evaluation_assignment_identity_index(conn) -> None:
    if await conn.scalar(
        text(
            "SELECT to_regclass("
            "'research.paper_validation_cohort_assignments') IS NOT NULL"
        )
    ):
        await conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS "
                "uq_paper_cohort_assignment_evaluation_identity "
                "ON research.paper_validation_cohort_assignments "
                "(cohort_id, assignment_id, validation_id, config_hash, "
                "experiment_hash)"
            )
        )


_PAPER_COHORT_TRIGGER_DDL: tuple[str, ...] = (
    "ALTER TABLE research.paper_validation_cohorts ADD COLUMN IF NOT EXISTS "
    "assignment_count INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE research.paper_validation_cohorts "
    "ALTER COLUMN assignment_count DROP DEFAULT",
    "CREATE OR REPLACE FUNCTION research.reject_paper_cohort_audit_mutation() "
    "RETURNS trigger AS $$ BEGIN RAISE EXCEPTION "
    "'research.% is append-only/immutable; % rejected', TG_TABLE_NAME, TG_OP "
    "USING ERRCODE = 'restrict_violation'; END; $$ LANGUAGE plpgsql",
    "CREATE OR REPLACE FUNCTION research.validate_paper_cohort_composition() "
    "RETURNS trigger AS $$ DECLARE target_cohort_id text; "
    "champion_count integer; challenger_count integer; assignment_count integer; "
    "expected_assignment_count integer; "
    "BEGIN target_cohort_id := NEW.cohort_id; "
    "SELECT count(*) FILTER (WHERE role = 'champion'), "
    "count(*) FILTER (WHERE role = 'challenger'), count(*) "
    "INTO champion_count, challenger_count, assignment_count "
    "FROM research.paper_validation_cohort_assignments "
    "WHERE cohort_id = target_cohort_id; "
    "SELECT c.assignment_count INTO expected_assignment_count "
    "FROM research.paper_validation_cohorts AS c "
    "WHERE c.cohort_id = target_cohort_id; "
    "IF champion_count <> 1 OR challenger_count > 2 "
    "OR assignment_count < 1 OR assignment_count > 3 "
    "OR assignment_count <> expected_assignment_count THEN "
    "RAISE EXCEPTION 'paper cohort % requires exactly one champion and at most "
    "two challengers', target_cohort_id "
    "USING ERRCODE = 'integrity_constraint_violation'; END IF; "
    "RETURN NEW; END; $$ LANGUAGE plpgsql",
    *tuple(
        statement
        for table in _PAPER_COHORT_AUDIT_TABLES
        for statement in (
            f"DROP TRIGGER IF EXISTS trg_{table}_immutable ON research.{table}",
            f"DROP TRIGGER IF EXISTS trg_rob849_{table}_immutable ON research.{table}",
            f"CREATE TRIGGER trg_rob849_{table}_immutable BEFORE UPDATE OR DELETE ON "
            f"research.{table} FOR EACH ROW EXECUTE FUNCTION "
            "research.reject_paper_cohort_audit_mutation()",
            f"DROP TRIGGER IF EXISTS trg_{table}_truncate_immutable ON "
            f"research.{table}",
            f"DROP TRIGGER IF EXISTS trg_rob849_{table}_truncate_immutable ON "
            f"research.{table}",
            f"CREATE TRIGGER trg_rob849_{table}_truncate_immutable BEFORE TRUNCATE ON "
            f"research.{table} FOR EACH STATEMENT EXECUTE FUNCTION "
            "research.reject_paper_cohort_audit_mutation()",
        )
    ),
    "DROP TRIGGER IF EXISTS trg_paper_cohort_composition_from_assignment ON "
    "research.paper_validation_cohort_assignments",
    "DROP TRIGGER IF EXISTS trg_paper_cohort_composition_from_cohort ON "
    "research.paper_validation_cohorts",
    "CREATE CONSTRAINT TRIGGER trg_paper_cohort_composition_from_cohort "
    "AFTER INSERT ON research.paper_validation_cohorts "
    "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION "
    "research.validate_paper_cohort_composition()",
    "CREATE CONSTRAINT TRIGGER trg_paper_cohort_composition_from_assignment "
    "AFTER INSERT ON research.paper_validation_cohort_assignments "
    "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION "
    "research.validate_paper_cohort_composition()",
)

_PAPER_EVALUATION_TRIGGER_DDL: tuple[str, ...] = (
    "CREATE UNIQUE INDEX IF NOT EXISTS "
    "uq_paper_cohort_assignment_evaluation_identity "
    "ON research.paper_validation_cohort_assignments "
    "(cohort_id, assignment_id, validation_id, config_hash, experiment_hash)",
    "CREATE INDEX IF NOT EXISTS ix_evaluation_epoch_assignment_started "
    "ON research.evaluation_epochs (cohort_id, assignment_id, started_at)",
    "CREATE OR REPLACE FUNCTION research.reject_evaluation_mutation() "
    "RETURNS trigger AS $$ BEGIN RAISE EXCEPTION "
    "'research.% is append-only/immutable; % rejected', TG_TABLE_NAME, TG_OP "
    "USING ERRCODE = 'restrict_violation'; END; $$ LANGUAGE plpgsql",
    "CREATE OR REPLACE FUNCTION research.validate_evaluation_completeness() "
    "RETURNS trigger AS $$ DECLARE target_id text; scorecard_count integer; "
    "view_count integer; verdict_count integer; BEGIN target_id := NEW.evaluation_id; "
    "SELECT count(*), count(DISTINCT view_name) INTO scorecard_count, view_count "
    "FROM research.evaluation_scorecards WHERE evaluation_id = target_id; "
    "IF scorecard_count <> 3 OR view_count <> 3 OR NOT EXISTS (SELECT 1 FROM "
    "research.evaluation_scorecards WHERE evaluation_id = target_id GROUP BY "
    "evaluation_id HAVING array_agg(view_name ORDER BY view_name) = "
    "ARRAY['alpaca_broker','binance_broker','canonical_shadow']::varchar[]) THEN "
    "RAISE EXCEPTION 'evaluation % requires exactly three scorecards', target_id "
    "USING ERRCODE = 'integrity_constraint_violation'; END IF; "
    "SELECT count(*) INTO verdict_count FROM research.evaluation_verdicts "
    "WHERE evaluation_id = target_id; IF verdict_count <> 1 THEN RAISE EXCEPTION "
    "'evaluation % requires exactly one verdict', target_id USING ERRCODE = "
    "'integrity_constraint_violation'; END IF; RETURN NEW; END; $$ LANGUAGE plpgsql",
    *tuple(
        statement
        for table in ("evaluation_scorecards", "evaluation_verdicts")
        for statement in (
            f"DROP TRIGGER IF EXISTS trg_rob850_{table}_complete ON research.{table}",
            f"CREATE CONSTRAINT TRIGGER trg_rob850_{table}_complete AFTER INSERT ON "
            f"research.{table} DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE "
            "FUNCTION research.validate_evaluation_completeness()",
        )
    ),
    *tuple(
        statement
        for table in _PAPER_EVALUATION_AUDIT_TABLES
        for statement in (
            f"DROP TRIGGER IF EXISTS trg_rob850_{table}_immutable ON research.{table}",
            f"CREATE TRIGGER trg_rob850_{table}_immutable BEFORE UPDATE OR "
            f"DELETE ON research.{table} FOR EACH ROW EXECUTE FUNCTION "
            "research.reject_evaluation_mutation()",
            f"DROP TRIGGER IF EXISTS trg_rob850_{table}_truncate_immutable ON "
            f"research.{table}",
            f"CREATE TRIGGER trg_rob850_{table}_truncate_immutable BEFORE "
            f"TRUNCATE ON research.{table} FOR EACH STATEMENT EXECUTE FUNCTION "
            "research.reject_evaluation_mutation()",
        )
    ),
)

_DDL_STATEMENTS: tuple[str, ...] = (
    "ALTER TABLE review.live_order_ledger ADD COLUMN IF NOT EXISTS last_reconcile_detail JSONB",
    """CREATE OR REPLACE FUNCTION review.reject_kis_us_inference_event_mutation()
       RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'KIS US inference audit is append-only'; END $$""",
    "DROP TRIGGER IF EXISTS kis_us_inference_event_immutable ON review.kis_us_inference_expiry_events",
    "CREATE TRIGGER kis_us_inference_event_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON review.kis_us_inference_expiry_events FOR EACH STATEMENT EXECUTE FUNCTION review.reject_kis_us_inference_event_mutation()",
    *_PAPER_COHORT_TRIGGER_DDL,
    *_PAPER_EVALUATION_TRIGGER_DDL,
    """
    CREATE TABLE IF NOT EXISTS review.kis_mock_position_baseline (
        order_attempt_id TEXT PRIMARY KEY REFERENCES review.kis_mock_dispatch_lineage(order_attempt_id),
        symbol TEXT NOT NULL,
        quantity BIGINT NOT NULL CHECK (quantity >= 0),
        read_digest TEXT NOT NULL CHECK (read_digest ~ '^[0-9a-f]{64}$'),
        observed_at TIMESTAMPTZ NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE OR REPLACE FUNCTION review.kis_mock_dispatch_immutable() RETURNS trigger
    LANGUAGE plpgsql AS $$ BEGIN
        RAISE EXCEPTION 'kis_mock_dispatch_append_only' USING ERRCODE = '23000';
    END $$
    """,
    "DROP TRIGGER IF EXISTS kis_mock_position_baseline_immutable ON review.kis_mock_position_baseline",
    """
    CREATE TRIGGER kis_mock_position_baseline_immutable
    BEFORE UPDATE OR DELETE OR TRUNCATE ON review.kis_mock_position_baseline
    FOR EACH STATEMENT EXECUTE FUNCTION review.kis_mock_dispatch_immutable()
    """,
    # ---- raw-SQL daily candle tables (logical schema only) ----
    # Production Alembic migrations turn these into Timescale hypertables.
    # Pytest runs on plain PostgreSQL, so mirror the table contract without
    # extension-specific storage details.
    """
    CREATE TABLE IF NOT EXISTS public.kr_candles_1d (
        time TIMESTAMPTZ NOT NULL,
        symbol TEXT NOT NULL,
        venue TEXT NOT NULL,
        open NUMERIC NOT NULL,
        high NUMERIC NOT NULL,
        low NUMERIC NOT NULL,
        close NUMERIC NOT NULL,
        volume NUMERIC NOT NULL,
        value NUMERIC NOT NULL,
        source TEXT NOT NULL,
        ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT ck_kr_candles_1d_venue CHECK (venue IN ('KRX', 'NTX')),
        CONSTRAINT uq_kr_candles_1d_time_symbol_venue
            UNIQUE (time, symbol, venue)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_kr_candles_1d_symbol_venue_time_desc
        ON public.kr_candles_1d (symbol, venue, time DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_kr_candles_1d_source_time
        ON public.kr_candles_1d (source, time DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS public.us_candles_1d (
        time TIMESTAMPTZ NOT NULL,
        symbol TEXT NOT NULL,
        exchange TEXT NOT NULL,
        open NUMERIC NOT NULL,
        high NUMERIC NOT NULL,
        low NUMERIC NOT NULL,
        close NUMERIC NOT NULL,
        adj_close NUMERIC,
        volume NUMERIC NOT NULL,
        value NUMERIC NOT NULL,
        source TEXT NOT NULL,
        ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT ck_us_candles_1d_exchange
            CHECK (exchange IN ('NASD', 'NYSE', 'AMEX')),
        CONSTRAINT uq_us_candles_1d_time_symbol_exchange
            UNIQUE (time, symbol, exchange)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_us_candles_1d_symbol_exchange_time_desc
        ON public.us_candles_1d (symbol, exchange, time DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_us_candles_1d_source_time
        ON public.us_candles_1d (source, time DESC)
    """,
    # ---- market_events / us_symbol_universe ----
    "ALTER TABLE market_events ADD COLUMN IF NOT EXISTS currency TEXT",
    # hk 6513 — provider evidence timestamps and our first-observation clock.
    # ``market_event_revisions`` itself comes from create_all; its append-only
    # triggers are mirrored here (non-ORM DDL).
    "ALTER TABLE market_events "
    "ADD COLUMN IF NOT EXISTS provider_created_at TIMESTAMPTZ",
    "ALTER TABLE market_events ADD COLUMN IF NOT EXISTS provider_created_raw TEXT",
    "ALTER TABLE market_events "
    "ADD COLUMN IF NOT EXISTS provider_updated_at TIMESTAMPTZ",
    "ALTER TABLE market_events ADD COLUMN IF NOT EXISTS provider_updated_raw TEXT",
    "ALTER TABLE market_events ADD COLUMN IF NOT EXISTS first_received_at TIMESTAMPTZ",
    """
    CREATE OR REPLACE FUNCTION public.market_event_revisions_reject_mutation()
    RETURNS trigger
    LANGUAGE plpgsql
    AS $$
    BEGIN
        RAISE EXCEPTION 'market_event_revisions is append-only'
            USING ERRCODE = 'restrict_violation';
    END
    $$
    """,
    "DROP TRIGGER IF EXISTS trg_market_event_revisions_append_only "
    "ON market_event_revisions",
    "CREATE TRIGGER trg_market_event_revisions_append_only "
    "BEFORE UPDATE OR DELETE ON market_event_revisions FOR EACH ROW "
    "EXECUTE FUNCTION public.market_event_revisions_reject_mutation()",
    "DROP TRIGGER IF EXISTS trg_market_event_revisions_truncate "
    "ON market_event_revisions",
    "CREATE TRIGGER trg_market_event_revisions_truncate "
    "BEFORE TRUNCATE ON market_event_revisions FOR EACH STATEMENT "
    "EXECUTE FUNCTION public.market_event_revisions_reject_mutation()",
    "ALTER TABLE us_symbol_universe ADD COLUMN IF NOT EXISTS is_common_stock BOOLEAN",
    # ---- analysis_artifacts ----
    "ALTER TABLE review.analysis_artifacts ADD COLUMN IF NOT EXISTS correlation_id TEXT",
    "ALTER TABLE review.analysis_artifacts ADD COLUMN IF NOT EXISTS account_scope TEXT",
    "ALTER TABLE review.analysis_artifacts ADD COLUMN IF NOT EXISTS content_hash TEXT",
    "ALTER TABLE review.analysis_artifacts "
    "ADD COLUMN IF NOT EXISTS version INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE review.analysis_artifacts ADD COLUMN IF NOT EXISTS readiness_label TEXT",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_analysis_artifacts_correlation_id "
    "ON review.analysis_artifacts (correlation_id)",
    # readiness_label CHECK (wrapped in DO $$ because Postgres has no
    # ADD CONSTRAINT IF NOT EXISTS; the body is unconditional so it can
    # belong here).
    "DO $$ BEGIN "
    "IF NOT EXISTS (SELECT 1 FROM pg_constraint "
    "WHERE conname = 'ck_analysis_artifacts_readiness_label') "
    "THEN ALTER TABLE review.analysis_artifacts "
    "ADD CONSTRAINT ck_analysis_artifacts_readiness_label "
    "CHECK (readiness_label IS NULL OR readiness_label IN ("
    "'screen_grade','not_decision_ready',"
    "'ready_for_order_review','blocked')); "
    "END IF; END $$",
    # ---- kis_live_order_ledger + live_order_ledger approval_hash / idempotency_key ----
    "ALTER TABLE review.kis_live_order_ledger ADD COLUMN IF NOT EXISTS approval_hash TEXT",
    "ALTER TABLE review.kis_live_order_ledger ADD COLUMN IF NOT EXISTS idempotency_key TEXT",
    "ALTER TABLE review.live_order_ledger ADD COLUMN IF NOT EXISTS approval_hash TEXT",
    "ALTER TABLE review.live_order_ledger ADD COLUMN IF NOT EXISTS idempotency_key TEXT",
    # ---- ROB-800: send-time exit_intent (loss_cut) on live/kis-live ledgers ----
    "ALTER TABLE review.kis_live_order_ledger ADD COLUMN IF NOT EXISTS exit_intent TEXT",
    "ALTER TABLE review.live_order_ledger ADD COLUMN IF NOT EXISTS exit_intent TEXT",
    # ---- invest_kr_fundamentals_snapshots (ROB-430) ----
    "ALTER TABLE invest_kr_fundamentals_snapshots ADD COLUMN IF NOT EXISTS week_high_52_date DATE",
    # ---- report snapshot metadata + diagnostics (review.investment_reports) ----
    "ALTER TABLE review.investment_reports ADD COLUMN IF NOT EXISTS snapshot_bundle_uuid UUID",
    "ALTER TABLE review.investment_reports ADD COLUMN IF NOT EXISTS snapshot_policy_version TEXT",
    "ALTER TABLE review.investment_reports ADD COLUMN IF NOT EXISTS snapshot_coverage_summary JSONB",
    "ALTER TABLE review.investment_reports ADD COLUMN IF NOT EXISTS snapshot_freshness_summary JSONB",
    "ALTER TABLE review.investment_reports ADD COLUMN IF NOT EXISTS source_conflicts JSONB",
    "ALTER TABLE review.investment_reports ADD COLUMN IF NOT EXISTS unavailable_sources JSONB",
    "ALTER TABLE review.investment_reports ADD COLUMN IF NOT EXISTS snapshot_report_diagnostics JSONB",
    "CREATE INDEX IF NOT EXISTS ix_investment_reports_snapshot_bundle_uuid "
    "ON review.investment_reports (snapshot_bundle_uuid)",
    # ROB-269 Phase 3 — hard-stale published-on guard
    "ALTER TABLE review.investment_reports DROP CONSTRAINT IF EXISTS "
    "ck_investment_reports_no_published_on_hard_stale",
    "ALTER TABLE review.investment_reports ADD CONSTRAINT "
    "ck_investment_reports_no_published_on_hard_stale "
    "CHECK ("
    "status <> 'published' "
    "OR snapshot_freshness_summary IS NULL "
    "OR ("
    "(snapshot_freshness_summary->>'overall') IS NOT NULL "
    "AND (snapshot_freshness_summary->>'overall') IN "
    "('fresh','soft_stale','partial')"
    "))",
    # ---- investment_report_items proposal-state columns + CHECKs (ROB-274) ----
    "ALTER TABLE review.investment_report_items ADD COLUMN IF NOT EXISTS operation TEXT",
    "ALTER TABLE review.investment_report_items ADD COLUMN IF NOT EXISTS target_ref JSONB",
    "ALTER TABLE review.investment_report_items ADD COLUMN IF NOT EXISTS current_state JSONB",
    "ALTER TABLE review.investment_report_items ADD COLUMN IF NOT EXISTS proposed_state JSONB",
    "ALTER TABLE review.investment_report_items ADD COLUMN IF NOT EXISTS diff JSONB",
    "ALTER TABLE review.investment_report_items ADD COLUMN IF NOT EXISTS apply_policy TEXT",
    "ALTER TABLE review.investment_report_items ADD COLUMN IF NOT EXISTS decision_bucket TEXT",
    "ALTER TABLE review.investment_report_items ADD COLUMN IF NOT EXISTS cited_symbol_report_uuid UUID",
    "ALTER TABLE review.investment_report_items "
    "ADD COLUMN IF NOT EXISTS cited_dimension_report_uuids UUID[] NOT NULL DEFAULT ARRAY[]::uuid[]",
    "ALTER TABLE review.investment_report_items "
    "ADD COLUMN IF NOT EXISTS cited_snapshot_uuids UUID[] NOT NULL DEFAULT ARRAY[]::uuid[]",
    "ALTER TABLE review.investment_report_items DROP CONSTRAINT IF EXISTS "
    "ck_investment_report_items_ck_investment_report_items_decision_bucket",
    "ALTER TABLE review.investment_report_items DROP CONSTRAINT IF EXISTS "
    "ck_investment_report_items_decision_bucket",
    "ALTER TABLE review.investment_report_items "
    "ADD CONSTRAINT ck_investment_report_items_decision_bucket "
    "CHECK ("
    "decision_bucket IS NULL OR decision_bucket IN ("
    "'new_buy_candidate','open_action','completed_or_existing','deferred_no_action','risk_watch'"
    "))",
    "CREATE INDEX IF NOT EXISTS ix_investment_report_items_operation_kind "
    "ON review.investment_report_items (operation, item_kind, status)",
    "ALTER TABLE review.investment_report_items DROP CONSTRAINT IF EXISTS "
    "ck_investment_report_items_operation",
    "ALTER TABLE review.investment_report_items "
    "ADD CONSTRAINT ck_investment_report_items_operation "
    "CHECK ("
    "operation IS NULL OR operation IN ("
    "'create','modify','cancel','keep','replace','review'"
    "))",
    "ALTER TABLE review.investment_report_items DROP CONSTRAINT IF EXISTS "
    "ck_investment_report_items_apply_policy",
    "ALTER TABLE review.investment_report_items "
    "ADD CONSTRAINT ck_investment_report_items_apply_policy "
    "CHECK ("
    "apply_policy IS NULL "
    "OR apply_policy = 'requires_user_approval'"
    ")",
    # Watch-invariant CHECKs (ROB-274): drop canonical + hashed names then recreate
    "ALTER TABLE review.investment_report_items DROP CONSTRAINT IF EXISTS "
    '"ck_investment_report_items_ck_investment_report_items_w_421e"',
    "ALTER TABLE review.investment_report_items DROP CONSTRAINT IF EXISTS "
    "ck_investment_report_items_watch_has_condition",
    "ALTER TABLE review.investment_report_items "
    "ADD CONSTRAINT ck_investment_report_items_watch_has_condition "
    "CHECK ("
    "item_kind <> 'watch' "
    "OR operation IN ('cancel','keep','review') "
    "OR watch_condition IS NOT NULL"
    ")",
    "ALTER TABLE review.investment_report_items DROP CONSTRAINT IF EXISTS "
    '"ck_investment_report_items_ck_investment_report_items_w_fdaa"',
    "ALTER TABLE review.investment_report_items DROP CONSTRAINT IF EXISTS "
    "ck_investment_report_items_watch_has_expiry",
    "ALTER TABLE review.investment_report_items "
    "ADD CONSTRAINT ck_investment_report_items_watch_has_expiry "
    "CHECK ("
    "item_kind <> 'watch' "
    "OR operation IN ('cancel','keep','review') "
    "OR valid_until IS NOT NULL"
    ")",
    # ---- ROB-455 decision-verb CHECK on investment_report_item_decisions ----
    # Unique to the helper session fixture before ROB-723; carries cancel/reprice.
    "ALTER TABLE review.investment_report_item_decisions DROP CONSTRAINT IF EXISTS "
    "ck_investment_report_item_decisions_ck_investment_repor_9aa6",
    "ALTER TABLE review.investment_report_item_decisions DROP CONSTRAINT IF EXISTS "
    "ck_investment_report_item_decisions_decision",
    "ALTER TABLE review.investment_report_item_decisions "
    "ADD CONSTRAINT ck_investment_report_item_decisions_decision "
    "CHECK (decision IN ('approve','deny','defer','skip',"
    "'partial_approve','cancel','reprice'))",
    # ---- kis_mock_order_ledger (ROB-321 + ROB-406) ----
    "ALTER TABLE review.kis_mock_order_ledger ADD COLUMN IF NOT EXISTS correlation_id TEXT",
    "ALTER TABLE review.kis_mock_order_ledger ADD COLUMN IF NOT EXISTS scalping_role TEXT",
    "ALTER TABLE review.kis_mock_order_ledger ADD COLUMN IF NOT EXISTS exit_reason TEXT",
    "ALTER TABLE review.kis_mock_order_ledger ADD COLUMN IF NOT EXISTS gross_pnl NUMERIC(20, 4)",
    "ALTER TABLE review.kis_mock_order_ledger ADD COLUMN IF NOT EXISTS net_pnl NUMERIC(20, 4)",
    "ALTER TABLE review.kis_mock_order_ledger DROP CONSTRAINT IF EXISTS "
    "kis_mock_ledger_lifecycle_state_allowed",
    "ALTER TABLE review.kis_mock_order_ledger DROP CONSTRAINT IF EXISTS "
    "ck_kis_mock_order_ledger_kis_mock_ledger_lifecycle_stat_8e10",
    "ALTER TABLE review.kis_mock_order_ledger "
    "ADD CONSTRAINT ck_kis_mock_order_ledger_kis_mock_ledger_lifecycle_stat_8e10 "
    "CHECK (lifecycle_state IN ("
    "'planned','previewed','submitted','accepted','pending',"
    "'fill','reconciled','stale','failed','anomaly','cancelled','expired'"
    "))",
    # ---- investment_watch_alerts (ROB-403) ----
    "ALTER TABLE review.investment_watch_alerts ADD COLUMN IF NOT EXISTS threshold_high NUMERIC(20,8)",
    "ALTER TABLE review.investment_watch_alerts ADD COLUMN IF NOT EXISTS conditions JSONB "
    "NOT NULL DEFAULT '[]'::jsonb",
    "ALTER TABLE review.investment_watch_alerts ADD COLUMN IF NOT EXISTS combine TEXT "
    "NOT NULL DEFAULT 'and'",
    "ALTER TABLE review.investment_watch_alerts DROP CONSTRAINT IF EXISTS "
    "ck_investment_watch_alerts_operator",
    "ALTER TABLE review.investment_watch_alerts DROP CONSTRAINT IF EXISTS "
    "ck_investment_watch_alerts_ck_investment_watch_alerts_operator",
    "ALTER TABLE review.investment_watch_alerts "
    "ADD CONSTRAINT ck_investment_watch_alerts_operator "
    "CHECK (operator IN ('above','below','between'))",
    "ALTER TABLE review.investment_watch_alerts DROP CONSTRAINT IF EXISTS "
    "ck_investment_watch_alerts_combine",
    "ALTER TABLE review.investment_watch_alerts DROP CONSTRAINT IF EXISTS "
    "ck_investment_watch_alerts_ck_investment_watch_alerts_combine",
    "ALTER TABLE review.investment_watch_alerts "
    "ADD CONSTRAINT ck_investment_watch_alerts_combine "
    "CHECK (combine IN ('and'))",
    # ---- investment_watch_events (ROB-403 / ROB-402) ----
    "ALTER TABLE review.investment_watch_events ADD COLUMN IF NOT EXISTS threshold_high NUMERIC(20,8)",
    "ALTER TABLE review.investment_watch_events DROP CONSTRAINT IF EXISTS "
    "ck_investment_watch_events_operator",
    "ALTER TABLE review.investment_watch_events DROP CONSTRAINT IF EXISTS "
    "ck_investment_watch_events_ck_investment_watch_events_operator",
    "ALTER TABLE review.investment_watch_events "
    "ADD CONSTRAINT ck_investment_watch_events_operator "
    "CHECK (operator IN ('above','below','between'))",
    # investment_watch_alerts.action_mode
    "ALTER TABLE review.investment_watch_alerts DROP CONSTRAINT IF EXISTS "
    "ck_investment_watch_alerts_action_mode",
    "ALTER TABLE review.investment_watch_alerts DROP CONSTRAINT IF EXISTS "
    "ck_investment_watch_alerts_ck_investment_watch_alerts_action_mode",
    "ALTER TABLE review.investment_watch_alerts DROP CONSTRAINT IF EXISTS "
    "ck_investment_watch_alerts_ck_investment_watch_alerts_a_646d",
    "ALTER TABLE review.investment_watch_alerts "
    "ADD CONSTRAINT ck_investment_watch_alerts_action_mode "
    "CHECK (action_mode IN ('notify_only','preview_only',"
    "'approval_required','auto_execute_mock'))",
    # investment_watch_events.action_mode (drop both hashed names + canonical)
    "ALTER TABLE review.investment_watch_events DROP CONSTRAINT IF EXISTS "
    "ck_investment_watch_events_action_mode",
    "ALTER TABLE review.investment_watch_events DROP CONSTRAINT IF EXISTS "
    "ck_investment_watch_events_ck_investment_watch_events_action_mode",
    "ALTER TABLE review.investment_watch_events DROP CONSTRAINT IF EXISTS "
    "ck_investment_watch_events_ck_investment_watch_events_a_05f0",
    "ALTER TABLE review.investment_watch_events DROP CONSTRAINT IF EXISTS "
    "ck_investment_watch_events_ck_investment_watch_events_ac_6a20",
    "ALTER TABLE review.investment_watch_events "
    "ADD CONSTRAINT ck_investment_watch_events_action_mode "
    "CHECK (action_mode IN ('notify_only','preview_only',"
    "'approval_required','auto_execute_mock'))",
    # investment_watch_events.outcome
    "ALTER TABLE review.investment_watch_events DROP CONSTRAINT IF EXISTS "
    "ck_investment_watch_events_outcome",
    "ALTER TABLE review.investment_watch_events DROP CONSTRAINT IF EXISTS "
    "ck_investment_watch_events_ck_investment_watch_events_outcome",
    "ALTER TABLE review.investment_watch_events "
    "ADD CONSTRAINT ck_investment_watch_events_outcome "
    "CHECK (outcome IN ('notified','review_required','preview_attached',"
    "'pending','executed','expired','ignored','failed'))",
    # ---- watch source-link semantics (ROB-1103) ----
    "ALTER TABLE review.investment_watch_alerts "
    "ALTER COLUMN source_report_uuid DROP NOT NULL",
    "ALTER TABLE review.investment_watch_alerts "
    "ALTER COLUMN source_item_uuid DROP NOT NULL",
    "ALTER TABLE review.investment_watch_events "
    "ALTER COLUMN source_report_uuid DROP NOT NULL",
    "ALTER TABLE review.investment_watch_events "
    "ALTER COLUMN source_item_uuid DROP NOT NULL",
    "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_constraint "
    "WHERE conrelid = 'review.investment_watch_alerts'::regclass "
    "AND conname = 'fk_investment_watch_alerts_source_report_uuid') THEN "
    "ALTER TABLE review.investment_watch_alerts "
    "ADD CONSTRAINT fk_investment_watch_alerts_source_report_uuid "
    "FOREIGN KEY (source_report_uuid) "
    "REFERENCES review.investment_reports (report_uuid) "
    "ON DELETE SET NULL NOT VALID; END IF; END $$",
    "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_constraint "
    "WHERE conrelid = 'review.investment_watch_alerts'::regclass "
    "AND conname = 'fk_investment_watch_alerts_source_item_uuid') THEN "
    "ALTER TABLE review.investment_watch_alerts "
    "ADD CONSTRAINT fk_investment_watch_alerts_source_item_uuid "
    "FOREIGN KEY (source_item_uuid) "
    "REFERENCES review.investment_report_items (item_uuid) "
    "ON DELETE SET NULL NOT VALID; END IF; END $$",
    # ---- trade_journals (ROB-405 / ROB-568) ----
    "ALTER TABLE review.trade_journals ADD COLUMN IF NOT EXISTS correlation_id TEXT",
    "ALTER TABLE review.trade_journals DROP CONSTRAINT IF EXISTS trade_journals_account_type",
    "ALTER TABLE review.trade_journals DROP CONSTRAINT IF EXISTS "
    "ck_trade_journals_trade_journals_account_type",
    "ALTER TABLE review.trade_journals "
    "ADD CONSTRAINT trade_journals_account_type "
    "CHECK (account_type IN ('live','paper','mock'))",
    # ---- report_item_uuid on live order ledgers (ROB-473) ----
    "ALTER TABLE review.kis_live_order_ledger ADD COLUMN IF NOT EXISTS report_item_uuid UUID",
    "ALTER TABLE review.live_order_ledger ADD COLUMN IF NOT EXISTS report_item_uuid UUID",
    "CREATE INDEX IF NOT EXISTS ix_kis_live_ledger_report_item_uuid "
    "ON review.kis_live_order_ledger (report_item_uuid)",
    "CREATE INDEX IF NOT EXISTS ix_live_ledger_report_item_uuid "
    "ON review.live_order_ledger (report_item_uuid)",
    # ---- ROB-568 US FX PnL fields (trade_journals + ledgers + retrospectives) ----
    "ALTER TABLE review.trade_journals ADD COLUMN IF NOT EXISTS buy_fx_rate NUMERIC(18, 4)",
    "ALTER TABLE review.trade_journals ADD COLUMN IF NOT EXISTS sell_fx_rate NUMERIC(18, 4)",
    "ALTER TABLE review.trade_journals ADD COLUMN IF NOT EXISTS fx_pnl_krw NUMERIC(20, 4)",
    "ALTER TABLE review.trade_journals ADD COLUMN IF NOT EXISTS security_pnl_usd NUMERIC(20, 4)",
    "ALTER TABLE review.trade_journals ADD COLUMN IF NOT EXISTS security_pnl_krw NUMERIC(20, 4)",
    "ALTER TABLE review.trade_journals ADD COLUMN IF NOT EXISTS total_pnl_krw NUMERIC(20, 4)",
    "ALTER TABLE review.trade_journals ADD COLUMN IF NOT EXISTS fx_rate_source TEXT",
    "ALTER TABLE review.trade_journals ADD COLUMN IF NOT EXISTS fx_pnl_accuracy TEXT",
    "ALTER TABLE review.live_order_ledger ADD COLUMN IF NOT EXISTS buy_fx_rate NUMERIC(18, 4)",
    "ALTER TABLE review.live_order_ledger ADD COLUMN IF NOT EXISTS sell_fx_rate NUMERIC(18, 4)",
    "ALTER TABLE review.live_order_ledger ADD COLUMN IF NOT EXISTS fx_pnl_krw NUMERIC(20, 4)",
    "ALTER TABLE review.live_order_ledger ADD COLUMN IF NOT EXISTS security_pnl_usd NUMERIC(20, 4)",
    "ALTER TABLE review.live_order_ledger ADD COLUMN IF NOT EXISTS security_pnl_krw NUMERIC(20, 4)",
    "ALTER TABLE review.live_order_ledger ADD COLUMN IF NOT EXISTS total_pnl_krw NUMERIC(20, 4)",
    "ALTER TABLE review.live_order_ledger ADD COLUMN IF NOT EXISTS fx_rate_source TEXT",
    "ALTER TABLE review.live_order_ledger ADD COLUMN IF NOT EXISTS fx_pnl_accuracy TEXT",
    "ALTER TABLE review.toss_live_order_ledger ADD COLUMN IF NOT EXISTS buy_fx_rate NUMERIC(18, 4)",
    "ALTER TABLE review.toss_live_order_ledger ADD COLUMN IF NOT EXISTS sell_fx_rate NUMERIC(18, 4)",
    "ALTER TABLE review.toss_live_order_ledger ADD COLUMN IF NOT EXISTS fx_pnl_krw NUMERIC(20, 4)",
    "ALTER TABLE review.toss_live_order_ledger ADD COLUMN IF NOT EXISTS security_pnl_usd NUMERIC(20, 4)",
    "ALTER TABLE review.toss_live_order_ledger ADD COLUMN IF NOT EXISTS security_pnl_krw NUMERIC(20, 4)",
    "ALTER TABLE review.toss_live_order_ledger ADD COLUMN IF NOT EXISTS total_pnl_krw NUMERIC(20, 4)",
    "ALTER TABLE review.toss_live_order_ledger ADD COLUMN IF NOT EXISTS fx_rate_source TEXT",
    "ALTER TABLE review.toss_live_order_ledger ADD COLUMN IF NOT EXISTS fx_pnl_accuracy TEXT",
    "ALTER TABLE review.trade_retrospectives ADD COLUMN IF NOT EXISTS buy_fx_rate NUMERIC(18, 4)",
    "ALTER TABLE review.trade_retrospectives ADD COLUMN IF NOT EXISTS sell_fx_rate NUMERIC(18, 4)",
    "ALTER TABLE review.trade_retrospectives ADD COLUMN IF NOT EXISTS fx_pnl_krw NUMERIC(20, 4)",
    "ALTER TABLE review.trade_retrospectives ADD COLUMN IF NOT EXISTS security_pnl_usd NUMERIC(20, 4)",
    "ALTER TABLE review.trade_retrospectives ADD COLUMN IF NOT EXISTS security_pnl_krw NUMERIC(20, 4)",
    "ALTER TABLE review.trade_retrospectives ADD COLUMN IF NOT EXISTS total_pnl_krw NUMERIC(20, 4)",
    "ALTER TABLE review.trade_retrospectives ADD COLUMN IF NOT EXISTS fx_rate_source TEXT",
    "ALTER TABLE review.trade_retrospectives ADD COLUMN IF NOT EXISTS fx_pnl_accuracy TEXT",
    # ---- trade_retrospectives account_mode CHECK ----
    "ALTER TABLE review.trade_retrospectives DROP CONSTRAINT IF EXISTS "
    "ck_trade_retrospectives_account_mode",
    "ALTER TABLE review.trade_retrospectives DROP CONSTRAINT IF EXISTS "
    "ck_trade_retrospectives_ck_trade_retrospectives_account_mode",
    "ALTER TABLE review.trade_retrospectives "
    "ADD CONSTRAINT ck_trade_retrospectives_account_mode "
    "CHECK (account_mode IN ('kis_mock','kiwoom_mock','kis_live','toss_live',"
    "'alpaca_paper','alpaca_paper_lab','upbit_live','paper'))",
    # ---- ROB-647 postmortem columns + CHECKs ----
    "ALTER TABLE review.trade_retrospectives ADD COLUMN IF NOT EXISTS trigger_type TEXT",
    "ALTER TABLE review.trade_retrospectives ADD COLUMN IF NOT EXISTS root_cause_class TEXT",
    "ALTER TABLE review.trade_retrospectives ADD COLUMN IF NOT EXISTS intended_vs_happened JSONB",
    "ALTER TABLE review.trade_retrospectives ADD COLUMN IF NOT EXISTS next_actions JSONB",
    "ALTER TABLE review.trade_retrospectives ADD COLUMN IF NOT EXISTS guardrail_fired TEXT",
    "ALTER TABLE review.trade_retrospectives ADD COLUMN IF NOT EXISTS policy_version TEXT",
    "ALTER TABLE review.trade_retrospectives DROP CONSTRAINT IF EXISTS "
    "ck_trade_retrospectives_trigger_type",
    "ALTER TABLE review.trade_retrospectives "
    "ADD CONSTRAINT ck_trade_retrospectives_trigger_type "
    "CHECK (trigger_type IS NULL OR trigger_type IN ("
    "'fill','partial_fill','rejected_order','cancelled','expired',"
    "'thesis_change','policy_violation','stale_evidence',"
    "'guardrail_block','stop_loss'))",
    "ALTER TABLE review.trade_retrospectives DROP CONSTRAINT IF EXISTS "
    "ck_trade_retrospectives_root_cause_class",
    "ALTER TABLE review.trade_retrospectives "
    "ADD CONSTRAINT ck_trade_retrospectives_root_cause_class "
    "CHECK (root_cause_class IS NULL OR root_cause_class IN ("
    "'user_input','analysis','policy','execution','harness'))",
    # ---- ROB-705 paper provenance (paper.paper_trades / paper_pending_orders) ----
    "ALTER TABLE paper.paper_trades ADD COLUMN IF NOT EXISTS correlation_id TEXT",
    "ALTER TABLE paper.paper_trades ADD COLUMN IF NOT EXISTS journal_id BIGINT",
    "ALTER TABLE paper.paper_trades ADD COLUMN IF NOT EXISTS artifact_uuid TEXT",
    "ALTER TABLE paper.paper_trades ADD COLUMN IF NOT EXISTS forecast_id TEXT",
    "ALTER TABLE paper.paper_pending_orders ADD COLUMN IF NOT EXISTS correlation_id TEXT",
    "ALTER TABLE paper.paper_pending_orders ADD COLUMN IF NOT EXISTS journal_id BIGINT",
    "ALTER TABLE paper.paper_pending_orders ADD COLUMN IF NOT EXISTS artifact_uuid TEXT",
    "ALTER TABLE paper.paper_pending_orders ADD COLUMN IF NOT EXISTS forecast_id TEXT",
    # ---- ROB-954 stable Alpaca-paper retrospective window ----
    "ALTER TABLE review.alpaca_paper_order_ledger "
    "ADD COLUMN IF NOT EXISTS terminalized_at TIMESTAMPTZ",
    "CREATE INDEX IF NOT EXISTS ix_alpaca_paper_ledger_terminalized_at "
    "ON review.alpaca_paper_order_ledger (terminalized_at)",
    # ---- benchmark_return_bps on scalping_daily_reviews (B-1) ----
    "ALTER TABLE scalping_daily_reviews ADD COLUMN IF NOT EXISTS benchmark_return_bps NUMERIC(12, 4)",
    # ---- ROB-734 mirror counterfactual metadata ----
    "ALTER TABLE review.kis_mock_order_ledger ADD COLUMN IF NOT EXISTS report_item_uuid UUID",
    "ALTER TABLE review.kis_mock_order_ledger ADD COLUMN IF NOT EXISTS mirror_cohort TEXT",
    "ALTER TABLE review.kis_mock_order_ledger ADD COLUMN IF NOT EXISTS mirror_source_bucket TEXT",
    "CREATE INDEX IF NOT EXISTS ix_kis_mock_ledger_report_item_uuid ON review.kis_mock_order_ledger (report_item_uuid)",
    "CREATE INDEX IF NOT EXISTS ix_kis_mock_ledger_mirror_cohort_created ON review.kis_mock_order_ledger (mirror_cohort, created_at)",
    "ALTER TABLE review.kis_mock_order_ledger DROP CONSTRAINT IF EXISTS ck_kis_mock_ledger_mirror_cohort",
    "ALTER TABLE review.kis_mock_order_ledger ADD CONSTRAINT ck_kis_mock_ledger_mirror_cohort CHECK (mirror_cohort IS NULL OR mirror_cohort IN ('mock_counterfactual'))",
    "ALTER TABLE review.kis_mock_order_ledger DROP CONSTRAINT IF EXISTS ck_kis_mock_ledger_mirror_source_bucket",
    "ALTER TABLE review.kis_mock_order_ledger ADD CONSTRAINT ck_kis_mock_ledger_mirror_source_bucket CHECK (mirror_source_bucket IS NULL OR mirror_source_bucket IN ('place_original','watch_trigger','deferred_min_rung'))",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_kis_mock_mirror_report_item_once ON review.kis_mock_order_ledger (mirror_cohort, report_item_uuid) WHERE mirror_cohort = 'mock_counterfactual' AND report_item_uuid IS NOT NULL",
    "ALTER TABLE review.trade_retrospectives DROP CONSTRAINT IF EXISTS uq_trade_retrospectives_correlation_id",
    "ALTER TABLE review.trade_retrospectives DROP CONSTRAINT IF EXISTS uq_trade_retrospectives_correlation_account",
    "ALTER TABLE review.trade_retrospectives ADD CONSTRAINT uq_trade_retrospectives_correlation_account UNIQUE (correlation_id, account_mode)",
    "ALTER TABLE review.order_proposals ADD COLUMN IF NOT EXISTS exit_intent TEXT",
    "ALTER TABLE review.order_proposals ADD COLUMN IF NOT EXISTS exit_reason TEXT",
    "ALTER TABLE review.order_proposals ADD COLUMN IF NOT EXISTS retrospective_id BIGINT",
    "ALTER TABLE review.order_proposals ADD COLUMN IF NOT EXISTS approval_issue_id TEXT",
    # ---- ROB-s257 E-2: rung void-reason observation group ----
    "ALTER TABLE review.order_proposal_rungs "
    "ADD COLUMN IF NOT EXISTS void_reason_group TEXT",
    "ALTER TABLE review.order_proposal_rungs DROP CONSTRAINT IF EXISTS "
    "ck_order_proposal_rungs_order_proposal_rungs_void_reason_group",
    "ALTER TABLE review.order_proposal_rungs ADD CONSTRAINT "
    "ck_order_proposal_rungs_order_proposal_rungs_void_reason_group "
    "CHECK (void_reason_group IS NULL OR void_reason_group IN ("
    + sql_in_list(RUNG_VOID_REASON_GROUPS)
    + "))",
    # ---- ROB-832: replace/cancel proposal group columns ----
    "ALTER TABLE review.order_proposals ADD COLUMN IF NOT EXISTS action TEXT",
    "ALTER TABLE review.order_proposals "
    "ADD COLUMN IF NOT EXISTS target_broker_order_id TEXT",
    "DO $$ BEGIN "
    "IF NOT EXISTS (SELECT 1 FROM pg_constraint "
    "WHERE conname = 'order_proposals_action' "
    "AND conrelid = 'review.order_proposals'::regclass) "
    "THEN ALTER TABLE review.order_proposals "
    "ADD CONSTRAINT order_proposals_action "
    "CHECK (action IS NULL OR action IN ('place','replace','cancel')); "
    "END IF; END $$",
    # ---- durable Telegram approval dispatch attempts ----
    "ALTER TABLE review.order_proposals "
    "ADD COLUMN IF NOT EXISTS approval_dispatch_state TEXT",
    "ALTER TABLE review.order_proposals "
    "ADD COLUMN IF NOT EXISTS approval_dispatch_attempt_id UUID",
    "ALTER TABLE review.order_proposals "
    "ADD COLUMN IF NOT EXISTS approval_dispatch_attempted_at TIMESTAMPTZ",
    "ALTER TABLE review.order_proposals "
    "ADD COLUMN IF NOT EXISTS approval_dispatch_failure_code TEXT",
    "ALTER TABLE review.order_proposals "
    "ADD COLUMN IF NOT EXISTS approval_dispatch_payload_chars BIGINT",
    "ALTER TABLE review.order_proposals "
    "ADD COLUMN IF NOT EXISTS approval_dispatch_card_kind TEXT",
    "ALTER TABLE review.order_proposals "
    "ADD COLUMN IF NOT EXISTS approval_dispatch_membership_revision INTEGER",
    "ALTER TABLE review.order_proposals "
    "ADD COLUMN IF NOT EXISTS approval_dispatch_membership_digest TEXT",
    "ALTER TABLE review.order_proposals "
    "ADD COLUMN IF NOT EXISTS approval_dispatch_published_at TIMESTAMPTZ",
    "ALTER TABLE review.order_proposals "
    "ADD COLUMN IF NOT EXISTS approval_dispatch_channel TEXT",
    "ALTER TABLE review.order_proposals "
    "ADD COLUMN IF NOT EXISTS approval_dispatch_scope_hash TEXT",
    "ALTER TABLE review.order_proposals "
    "ADD COLUMN IF NOT EXISTS approval_dispatch_evidence_hash TEXT",
    "ALTER TABLE review.order_proposals "
    "ADD COLUMN IF NOT EXISTS approved_by_channel TEXT",
    "ALTER TABLE review.order_proposals "
    "ADD COLUMN IF NOT EXISTS approved_by_subject TEXT",
    "ALTER TABLE review.order_proposal_approval_dispatch_attempts "
    "ADD COLUMN IF NOT EXISTS error_classification TEXT",
    "ALTER TABLE review.order_proposal_approval_dispatch_attempts "
    "ADD COLUMN IF NOT EXISTS card_kind TEXT",
    "ALTER TABLE review.order_proposal_approval_dispatch_attempts "
    "ADD COLUMN IF NOT EXISTS membership_revision INTEGER",
    "ALTER TABLE review.order_proposal_approval_dispatch_attempts "
    "ADD COLUMN IF NOT EXISTS membership_digest TEXT",
    "ALTER TABLE review.order_proposal_approval_dispatch_attempts "
    "ADD COLUMN IF NOT EXISTS channel TEXT NOT NULL DEFAULT 'telegram'",
    "ALTER TABLE review.order_proposal_approval_dispatch_attempts "
    "ADD COLUMN IF NOT EXISTS scope_hash TEXT",
    "ALTER TABLE review.order_proposal_approval_dispatch_attempts "
    "ADD COLUMN IF NOT EXISTS evidence_hash TEXT",
    "ALTER TABLE review.order_proposal_approval_dispatch_attempts "
    "ADD COLUMN IF NOT EXISTS publication_ref_digest TEXT",
    # Intermediate R1/R2 test schemas may contain attempts without the final
    # immutable binding columns. Those rows cannot truthfully be repaired, so
    # discard only invalid rows in the disposable test ledger before applying
    # production-equivalent NOT NULL/CHECK constraints.
    "DELETE FROM review.order_proposal_approval_dispatch_attempts "
    "WHERE attempt_id IS NULL OR proposal_pk IS NULL OR state IS NULL "
    "OR state NOT IN "
    "('pending','sent_current','sent_superseded','failed',"
    "'partial_failed','failed_superseded') "
    "OR attempted_at IS NULL OR payload_chars IS NULL "
    "OR context_message_count IS NULL OR card_kind IS NULL "
    "OR card_kind NOT IN "
    "('manual','reconfirm','auto_veto','loss_cut_confirmation') "
    "OR membership_revision IS NULL OR membership_digest IS NULL "
    "OR created_at IS NULL OR updated_at IS NULL",
    *(
        "ALTER TABLE review.order_proposal_approval_dispatch_attempts "
        f"ALTER COLUMN {column} SET NOT NULL"
        for column in (
            "attempt_id",
            "proposal_pk",
            "state",
            "attempted_at",
            "payload_chars",
            "context_message_count",
            "card_kind",
            "channel",
            "membership_revision",
            "membership_digest",
            "created_at",
            "updated_at",
        )
    ),
    "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_constraint "
    "WHERE conname = 'order_proposals_approval_dispatch_state' "
    "AND conrelid = 'review.order_proposals'::regclass) THEN "
    "ALTER TABLE review.order_proposals "
    "ADD CONSTRAINT order_proposals_approval_dispatch_state "
    "CHECK (approval_dispatch_state IS NULL OR "
    "approval_dispatch_state IN "
    "('pending','sent_current','sent_superseded','failed',"
    "'partial_failed','failed_superseded')); "
    "END IF; END $$",
    "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_constraint "
    "WHERE conname = 'order_proposals_approval_dispatch_channel' "
    "AND conrelid = 'review.order_proposals'::regclass) THEN "
    "ALTER TABLE review.order_proposals "
    "ADD CONSTRAINT order_proposals_approval_dispatch_channel "
    "CHECK (approval_dispatch_channel IS NULL OR "
    "approval_dispatch_channel IN ('telegram','web')); "
    "END IF; END $$",
    "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_constraint "
    "WHERE conname = 'order_proposals_approved_by_channel' "
    "AND conrelid = 'review.order_proposals'::regclass) THEN "
    "ALTER TABLE review.order_proposals "
    "ADD CONSTRAINT order_proposals_approved_by_channel "
    "CHECK (approved_by_channel IS NULL OR "
    "approved_by_channel IN ('telegram','web')); "
    "END IF; END $$",
    "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_constraint "
    "WHERE conname = 'order_proposal_approval_dispatch_attempt_channel' "
    "AND conrelid = "
    "'review.order_proposal_approval_dispatch_attempts'::regclass) THEN "
    "ALTER TABLE review.order_proposal_approval_dispatch_attempts "
    "ADD CONSTRAINT order_proposal_approval_dispatch_attempt_channel "
    "CHECK (channel IN ('telegram','web')); "
    "END IF; END $$",
    "CREATE OR REPLACE FUNCTION "
    "review.reject_order_proposal_approval_event_mutation() "
    "RETURNS trigger AS $$ BEGIN RAISE EXCEPTION "
    "'order proposal approval events are append-only' "
    "USING ERRCODE = 'restrict_violation'; END; $$ LANGUAGE plpgsql",
    "DROP TRIGGER IF EXISTS trg_order_proposal_approval_events_append_only "
    "ON review.order_proposal_approval_events",
    "CREATE TRIGGER trg_order_proposal_approval_events_append_only "
    "BEFORE UPDATE OR DELETE ON review.order_proposal_approval_events "
    "FOR EACH ROW EXECUTE FUNCTION "
    "review.reject_order_proposal_approval_event_mutation()",
    "DROP TRIGGER IF EXISTS "
    "trg_order_proposal_approval_events_truncate_append_only "
    "ON review.order_proposal_approval_events",
    "CREATE TRIGGER trg_order_proposal_approval_events_truncate_append_only "
    "BEFORE TRUNCATE ON review.order_proposal_approval_events "
    "FOR EACH STATEMENT EXECUTE FUNCTION "
    "review.reject_order_proposal_approval_event_mutation()",
    "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_constraint "
    "WHERE conname = 'order_proposals_approval_dispatch_card_kind' "
    "AND conrelid = 'review.order_proposals'::regclass) THEN "
    "ALTER TABLE review.order_proposals "
    "ADD CONSTRAINT order_proposals_approval_dispatch_card_kind "
    "CHECK (approval_dispatch_card_kind IS NULL OR "
    "approval_dispatch_card_kind IN "
    "('manual','reconfirm','auto_veto','loss_cut_confirmation')); "
    "END IF; END $$",
    "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_constraint "
    "WHERE conname = 'order_proposal_approval_dispatch_attempt_state' "
    "AND conrelid = "
    "'review.order_proposal_approval_dispatch_attempts'::regclass) THEN "
    "ALTER TABLE review.order_proposal_approval_dispatch_attempts "
    "ADD CONSTRAINT order_proposal_approval_dispatch_attempt_state "
    "CHECK (state IN "
    "('pending','sent_current','sent_superseded','failed',"
    "'partial_failed','failed_superseded')); "
    "END IF; END $$",
    "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_constraint "
    "WHERE conname = 'order_proposal_approval_dispatch_attempt_card_kind' "
    "AND conrelid = "
    "'review.order_proposal_approval_dispatch_attempts'::regclass) THEN "
    "ALTER TABLE review.order_proposal_approval_dispatch_attempts "
    "ADD CONSTRAINT order_proposal_approval_dispatch_attempt_card_kind "
    "CHECK (card_kind IN "
    "('manual','reconfirm','auto_veto','loss_cut_confirmation')); "
    "END IF; END $$",
    "ALTER TABLE review.order_proposal_approval_batches "
    "ADD COLUMN IF NOT EXISTS approval_dispatch_state TEXT",
    "ALTER TABLE review.order_proposal_approval_batches "
    "ADD COLUMN IF NOT EXISTS approval_dispatch_attempt_id UUID",
    "ALTER TABLE review.order_proposal_approval_batches "
    "ADD COLUMN IF NOT EXISTS approval_dispatch_attempted_at TIMESTAMPTZ",
    "ALTER TABLE review.order_proposal_approval_batches "
    "ADD COLUMN IF NOT EXISTS approval_dispatch_published_at TIMESTAMPTZ",
    "ALTER TABLE review.order_proposal_approval_batches "
    "ADD COLUMN IF NOT EXISTS approval_dispatch_failure_code TEXT",
    "ALTER TABLE review.order_proposal_approval_batches "
    "ADD COLUMN IF NOT EXISTS approval_dispatch_payload_chars BIGINT",
    "ALTER TABLE review.order_proposal_approval_batches "
    "ADD COLUMN IF NOT EXISTS telegram_status_code INTEGER",
    "ALTER TABLE review.order_proposal_approval_batches "
    "ADD COLUMN IF NOT EXISTS telegram_error_code INTEGER",
    "ALTER TABLE review.order_proposal_approval_batches "
    "ADD COLUMN IF NOT EXISTS error_classification TEXT",
    "ALTER TABLE review.order_proposal_approval_batches "
    "ADD COLUMN IF NOT EXISTS membership_revision INTEGER",
    "ALTER TABLE review.order_proposal_approval_batches "
    "ADD COLUMN IF NOT EXISTS membership_digest TEXT",
    "ALTER TABLE review.order_proposal_approval_batches "
    "ADD COLUMN IF NOT EXISTS membership_frozen_at TIMESTAMPTZ",
    "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_constraint "
    "WHERE conname = 'order_proposal_approval_batches_dispatch_state' "
    "AND conrelid = "
    "'review.order_proposal_approval_batches'::regclass) THEN "
    "ALTER TABLE review.order_proposal_approval_batches "
    "ADD CONSTRAINT order_proposal_approval_batches_dispatch_state "
    "CHECK (approval_dispatch_state IS NULL OR "
    "approval_dispatch_state IN "
    "('pending','sent_current','sent_superseded','failed',"
    "'partial_failed','failed_superseded')); "
    "END IF; END $$",
    "ALTER TABLE review.order_proposal_approval_batch_members "
    "ADD COLUMN IF NOT EXISTS membership_revision INTEGER",
    "ALTER TABLE review.order_proposal_approval_batch_members "
    "ADD COLUMN IF NOT EXISTS approval_dispatch_attempt_id_snapshot UUID",
    "ALTER TABLE review.order_proposal_approval_batch_members "
    "ADD COLUMN IF NOT EXISTS approval_membership_revision_snapshot INTEGER",
    "ALTER TABLE review.order_proposal_approval_batch_members "
    "ADD COLUMN IF NOT EXISTS approval_membership_digest_snapshot TEXT",
    "ALTER TABLE review.order_proposal_approval_batch_members "
    "ADD COLUMN IF NOT EXISTS approval_card_kind_snapshot TEXT",
    # ---- ROB-846: append-only trial-child columns on research.backtest_runs +
    # run/config/data hash linkage on research.promotion_candidates. create_all
    # skips existing tables, so a persistent test DB needs these ALTERs (they
    # are no-ops on a fresh DB where create_all already built the ORM shape).
    "ALTER TABLE research.backtest_runs ALTER COLUMN runner TYPE VARCHAR(64)",
    "ALTER TABLE research.backtest_runs "
    "ADD COLUMN IF NOT EXISTS strategy_experiment_id BIGINT",
    "ALTER TABLE research.backtest_runs ADD COLUMN IF NOT EXISTS trial_index INTEGER",
    "ALTER TABLE research.backtest_runs ADD COLUMN IF NOT EXISTS seed BIGINT",
    "ALTER TABLE research.backtest_runs "
    "ADD COLUMN IF NOT EXISTS information_cutoff TIMESTAMPTZ",
    "ALTER TABLE research.backtest_runs "
    "ADD COLUMN IF NOT EXISTS trial_status VARCHAR(16)",
    "ALTER TABLE research.backtest_runs "
    "ADD COLUMN IF NOT EXISTS gate_artifact_hash VARCHAR(64)",
    "ALTER TABLE research.backtest_runs "
    "ADD COLUMN IF NOT EXISTS trial_idempotency_key VARCHAR(128)",
    "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_constraint "
    "WHERE conname='fk_research_backtest_runs_experiment_id' "
    "AND conrelid='research.backtest_runs'::regclass) THEN "
    "ALTER TABLE research.backtest_runs "
    "ADD CONSTRAINT fk_research_backtest_runs_experiment_id "
    "FOREIGN KEY (strategy_experiment_id) "
    "REFERENCES research.strategy_experiments(id) ON DELETE RESTRICT; "
    "END IF; END $$",
    "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_constraint "
    "WHERE conname='uq_research_backtest_runs_experiment_trial_index' "
    "AND conrelid='research.backtest_runs'::regclass) THEN "
    "ALTER TABLE research.backtest_runs "
    "ADD CONSTRAINT uq_research_backtest_runs_experiment_trial_index "
    "UNIQUE (strategy_experiment_id, trial_index); END IF; END $$",
    "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_constraint "
    "WHERE conname='uq_research_backtest_runs_experiment_idempotency' "
    "AND conrelid='research.backtest_runs'::regclass) THEN "
    "ALTER TABLE research.backtest_runs "
    "ADD CONSTRAINT uq_research_backtest_runs_experiment_idempotency "
    "UNIQUE (strategy_experiment_id, trial_idempotency_key); END IF; END $$",
    "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_constraint "
    "WHERE conrelid='research.backtest_runs'::regclass AND contype='c' "
    "AND pg_get_constraintdef(oid) LIKE '%trial_status%') THEN "
    "ALTER TABLE research.backtest_runs "
    "ADD CONSTRAINT ck_research_backtest_runs_trial_status "
    "CHECK (trial_status IS NULL OR trial_status IN "
    "('completed','rejected','crashed','timeout')); END IF; END $$",
    "CREATE INDEX IF NOT EXISTS ix_research_backtest_runs_experiment "
    "ON research.backtest_runs (strategy_experiment_id, trial_index)",
    # trial all-or-none integrity (NOT VALID: enforce new rows, skip legacy)
    "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_constraint "
    "WHERE conname='ck_research_backtest_runs_trial_all_or_none' "
    "AND conrelid='research.backtest_runs'::regclass) THEN "
    "ALTER TABLE research.backtest_runs "
    "ADD CONSTRAINT ck_research_backtest_runs_trial_all_or_none CHECK ("
    "(strategy_experiment_id IS NULL AND trial_index IS NULL "
    "AND trial_status IS NULL AND trial_idempotency_key IS NULL "
    "AND seed IS NULL AND information_cutoff IS NULL "
    "AND gate_artifact_hash IS NULL) "
    "OR (strategy_experiment_id IS NOT NULL AND trial_index IS NOT NULL "
    "AND trial_status IS NOT NULL)) NOT VALID; END IF; END $$",
    "ALTER TABLE research.promotion_candidates "
    "ADD COLUMN IF NOT EXISTS experiment_id VARCHAR(64)",
    "ALTER TABLE research.promotion_candidates "
    "ADD COLUMN IF NOT EXISTS run_config_hash VARCHAR(64)",
    "ALTER TABLE research.promotion_candidates "
    "ADD COLUMN IF NOT EXISTS run_data_hash VARCHAR(64)",
    # AC#5: new promotion candidates must carry full identity (NOT VALID keeps
    # any legacy null-identity rows for compat, blocks new incomplete writes)
    "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_constraint "
    "WHERE conname='ck_research_promotion_candidates_identity_complete' "
    "AND conrelid='research.promotion_candidates'::regclass) THEN "
    "ALTER TABLE research.promotion_candidates "
    "ADD CONSTRAINT ck_research_promotion_candidates_identity_complete CHECK ("
    "experiment_id IS NOT NULL AND run_config_hash IS NOT NULL "
    "AND run_data_hash IS NOT NULL) NOT VALID; END IF; END $$",
    # ---- ROB-846: append-only immutability triggers (mirror of the migration)
    # research.strategy_experiments rows are fully immutable; research.backtest_runs
    # rows are immutable only when they are trials (strategy_experiment_id NOT NULL),
    # so legacy summary upserts still work.
    "CREATE OR REPLACE FUNCTION research.reject_strategy_experiment_mutation() "
    "RETURNS trigger AS $$ BEGIN "
    "RAISE EXCEPTION "
    "'research.strategy_experiments is append-only/immutable; % rejected', TG_OP "
    "USING ERRCODE = 'restrict_violation'; "
    "END; $$ LANGUAGE plpgsql",
    "DROP TRIGGER IF EXISTS trg_strategy_experiments_immutable "
    "ON research.strategy_experiments",
    "CREATE TRIGGER trg_strategy_experiments_immutable "
    "BEFORE UPDATE OR DELETE ON research.strategy_experiments "
    "FOR EACH ROW EXECUTE FUNCTION research.reject_strategy_experiment_mutation()",
    "CREATE OR REPLACE FUNCTION research.reject_backtest_trial_mutation() "
    "RETURNS trigger AS $$ BEGIN "
    "IF TG_OP = 'DELETE' THEN "
    "IF OLD.strategy_experiment_id IS NOT NULL THEN "
    "RAISE EXCEPTION "
    "'research.backtest_runs trial rows are append-only; DELETE rejected on id=%', "
    "OLD.id USING ERRCODE = 'restrict_violation'; "
    "END IF; RETURN OLD; "
    "END IF; "
    "IF OLD.strategy_experiment_id IS NOT NULL "
    "OR NEW.strategy_experiment_id IS NOT NULL THEN "
    "RAISE EXCEPTION "
    "'research.backtest_runs trial rows are append-only; UPDATE/convert rejected on id=%', "
    "OLD.id USING ERRCODE = 'restrict_violation'; "
    "END IF; "
    "RETURN NEW; "
    "END; $$ LANGUAGE plpgsql",
    "DROP TRIGGER IF EXISTS trg_backtest_runs_trial_immutable "
    "ON research.backtest_runs",
    "CREATE TRIGGER trg_backtest_runs_trial_immutable "
    "BEFORE UPDATE OR DELETE ON research.backtest_runs "
    "FOR EACH ROW EXECUTE FUNCTION research.reject_backtest_trial_mutation()",
    # ---- ROB-1115: strategy learning memory is immutable including TRUNCATE.
    "CREATE OR REPLACE FUNCTION "
    "research.reject_strategy_learning_event_mutation() "
    "RETURNS trigger AS $$ BEGIN "
    "RAISE EXCEPTION "
    "'research.strategy_learning_events is append-only/immutable; % rejected', TG_OP "
    "USING ERRCODE = 'restrict_violation'; "
    "END; $$ LANGUAGE plpgsql",
    "DROP TRIGGER IF EXISTS trg_strategy_learning_events_immutable "
    "ON research.strategy_learning_events",
    "CREATE TRIGGER trg_strategy_learning_events_immutable "
    "BEFORE UPDATE OR DELETE ON research.strategy_learning_events "
    "FOR EACH ROW EXECUTE FUNCTION "
    "research.reject_strategy_learning_event_mutation()",
    "DROP TRIGGER IF EXISTS trg_strategy_learning_events_truncate_immutable "
    "ON research.strategy_learning_events",
    "CREATE TRIGGER trg_strategy_learning_events_truncate_immutable "
    "BEFORE TRUNCATE ON research.strategy_learning_events "
    "FOR EACH STATEMENT EXECUTE FUNCTION "
    "research.reject_strategy_learning_event_mutation()",
    # ---- ROB-1036: invalid-sample eligibility tables are append-only.
    # The tables themselves come from the ORM metadata above; these trigger
    # functions are non-ORM DDL mirroring the Alembic revision.
    "CREATE OR REPLACE FUNCTION review.reject_invalid_sample_mutation() "
    "RETURNS trigger AS $$ BEGIN RAISE EXCEPTION "
    "'review.% is append-only; % rejected', TG_TABLE_NAME, TG_OP "
    "USING ERRCODE = 'restrict_violation'; END; $$ LANGUAGE plpgsql",
    *tuple(
        statement
        for table in (
            "sample_eligibility_decisions",
            "invalid_sample_cleanup_bindings",
            "invalid_sample_cleanup_lifecycle_events",
        )
        for statement in (
            f"DROP TRIGGER IF EXISTS trg_rob1036_{table}_append_only ON review.{table}",
            f"CREATE TRIGGER trg_rob1036_{table}_append_only "
            f"BEFORE UPDATE OR DELETE ON review.{table} "
            "FOR EACH ROW EXECUTE FUNCTION review.reject_invalid_sample_mutation()",
            f"DROP TRIGGER IF EXISTS trg_rob1036_{table}_truncate_append_only "
            f"ON review.{table}",
            f"CREATE TRIGGER trg_rob1036_{table}_truncate_append_only "
            f"BEFORE TRUNCATE ON review.{table} "
            "FOR EACH STATEMENT EXECUTE FUNCTION "
            "review.reject_invalid_sample_mutation()",
        )
    ),
    # ---- ROB-848: immutable paper-validation audit + experiment hash binding
    # Tables/checks/FKs are owned by the ORM metadata above; these PostgreSQL
    # trigger functions are non-ORM DDL and mirror the Alembic revision.
    "CREATE OR REPLACE FUNCTION "
    "research.reject_paper_validation_audit_mutation() "
    "RETURNS trigger AS $$ BEGIN "
    "RAISE EXCEPTION "
    "'research.% is append-only/immutable; % rejected', TG_TABLE_NAME, TG_OP "
    "USING ERRCODE = 'restrict_violation'; "
    "END; $$ LANGUAGE plpgsql",
    "ALTER TABLE research.paper_validation_state_transitions "
    "ADD COLUMN IF NOT EXISTS input_bundle_id VARCHAR(128) "
    "NOT NULL DEFAULT 'bootstrap-legacy'",
    "ALTER TABLE research.paper_validation_state_transitions "
    "ALTER COLUMN input_bundle_id DROP DEFAULT",
    "ALTER TABLE research.paper_validation_state_transitions "
    "ADD COLUMN IF NOT EXISTS policy_version VARCHAR(128) "
    "NOT NULL DEFAULT 'bootstrap-legacy'",
    "ALTER TABLE research.paper_validation_state_transitions "
    "ALTER COLUMN policy_version DROP DEFAULT",
    "ALTER TABLE research.paper_validation_state_transitions "
    "DROP CONSTRAINT IF EXISTS ck_paper_validation_transition_actor_role",
    "ALTER TABLE research.paper_validation_state_transitions "
    "ADD CONSTRAINT ck_paper_validation_transition_actor_role "
    "CHECK (actor_role IN ('operator','system'))",
    "ALTER TABLE research.strategy_hypothesis_drafts "
    "DROP CONSTRAINT IF EXISTS ck_strategy_hypothesis_draft_universe_array",
    "ALTER TABLE research.strategy_hypothesis_drafts "
    "ADD CONSTRAINT ck_strategy_hypothesis_draft_universe_array "
    "CHECK (jsonb_typeof(universe) = 'array')",
    "ALTER TABLE research.strategy_hypothesis_drafts "
    "DROP CONSTRAINT IF EXISTS ck_strategy_hypothesis_draft_entry_criteria_array",
    "ALTER TABLE research.strategy_hypothesis_drafts "
    "ADD CONSTRAINT ck_strategy_hypothesis_draft_entry_criteria_array "
    "CHECK (jsonb_typeof(entry_criteria) = 'array')",
    "ALTER TABLE research.strategy_hypothesis_drafts "
    "DROP CONSTRAINT IF EXISTS ck_strategy_hypothesis_draft_exit_criteria_array",
    "ALTER TABLE research.strategy_hypothesis_drafts "
    "ADD CONSTRAINT ck_strategy_hypothesis_draft_exit_criteria_array "
    "CHECK (jsonb_typeof(exit_criteria) = 'array')",
    "ALTER TABLE research.strategy_hypothesis_drafts "
    "DROP CONSTRAINT IF EXISTS "
    "ck_strategy_hypothesis_draft_invalidation_criteria_array",
    "ALTER TABLE research.strategy_hypothesis_drafts "
    "ADD CONSTRAINT ck_strategy_hypothesis_draft_invalidation_criteria_array "
    "CHECK (jsonb_typeof(invalidation_criteria) = 'array')",
    "ALTER TABLE research.strategy_hypothesis_drafts "
    "DROP CONSTRAINT IF EXISTS ck_strategy_hypothesis_draft_data_requirements_array",
    "ALTER TABLE research.strategy_hypothesis_drafts "
    "ADD CONSTRAINT ck_strategy_hypothesis_draft_data_requirements_array "
    "CHECK (jsonb_typeof(data_requirements) = 'array')",
    "ALTER TABLE research.strategy_hypothesis_drafts "
    "DROP CONSTRAINT IF EXISTS ck_strategy_hypothesis_draft_cited_evidence_array",
    "ALTER TABLE research.strategy_hypothesis_drafts "
    "ADD CONSTRAINT ck_strategy_hypothesis_draft_cited_evidence_array "
    "CHECK (jsonb_typeof(cited_evidence) = 'array')",
    "ALTER TABLE research.paper_validation_postmortem_reviews "
    "DROP CONSTRAINT IF EXISTS ck_paper_validation_review_cited_evidence_array",
    "ALTER TABLE research.paper_validation_postmortem_reviews "
    "ADD CONSTRAINT ck_paper_validation_review_cited_evidence_array "
    "CHECK (jsonb_typeof(cited_evidence) = 'array')",
    "CREATE OR REPLACE FUNCTION "
    "research.validate_paper_validation_experiment_identity() "
    "RETURNS trigger AS $$ DECLARE "
    "registered research.strategy_experiments%ROWTYPE; "
    "BEGIN SELECT * INTO registered FROM research.strategy_experiments "
    "WHERE experiment_id = NEW.experiment_id; "
    "IF NOT FOUND THEN RAISE EXCEPTION "
    "'paper validation experiment % is not registered', NEW.experiment_id "
    "USING ERRCODE = 'foreign_key_violation'; END IF; "
    "IF NEW.experiment_hash <> NEW.experiment_id "
    "OR NEW.strategy_version_id <> registered.strategy_version "
    "OR NEW.strategy_hash <> registered.strategy_hash "
    "OR NEW.config_hash <> registered.frozen_config_hash "
    "OR NEW.policy_hash <> registered.policy_hash THEN "
    "RAISE EXCEPTION 'paper validation experiment identity mismatch for %', "
    "NEW.experiment_id USING ERRCODE = 'integrity_constraint_violation'; "
    "END IF; RETURN NEW; END; $$ LANGUAGE plpgsql",
    "CREATE OR REPLACE FUNCTION "
    "research.validate_paper_validation_transition_history() "
    "RETURNS trigger AS $$ DECLARE "
    "previous research.paper_validation_state_transitions%ROWTYPE; "
    "BEGIN PERFORM pg_advisory_xact_lock(hashtextextended(NEW.validation_id, 0)); "
    "SELECT * INTO previous FROM research.paper_validation_state_transitions "
    "WHERE validation_id = NEW.validation_id ORDER BY sequence DESC LIMIT 1; "
    "IF NOT FOUND THEN "
    "IF NEW.sequence <> 1 OR NEW.prior_state IS NOT NULL "
    "OR NEW.new_state <> 'draft' THEN RAISE EXCEPTION "
    "'paper validation history continuity mismatch for %', NEW.validation_id "
    "USING ERRCODE = 'integrity_constraint_violation'; END IF; "
    "ELSIF NEW.sequence = previous.sequence THEN RETURN NEW; "
    "ELSIF NEW.sequence <> previous.sequence + 1 "
    "OR NEW.prior_state IS DISTINCT FROM previous.new_state "
    "OR NEW.validation_version <> previous.validation_version "
    "OR NEW.experiment_id <> previous.experiment_id "
    "OR NEW.strategy_version_id <> previous.strategy_version_id "
    "OR NEW.cohort_id <> previous.cohort_id "
    "OR NEW.experiment_hash <> previous.experiment_hash "
    "OR NEW.cohort_hash <> previous.cohort_hash "
    "OR NEW.strategy_hash <> previous.strategy_hash "
    "OR NEW.config_hash <> previous.config_hash "
    "OR NEW.policy_hash <> previous.policy_hash "
    "OR NEW.input_hash <> previous.input_hash THEN RAISE EXCEPTION "
    "'paper validation history continuity mismatch for %', NEW.validation_id "
    "USING ERRCODE = 'integrity_constraint_violation'; END IF; "
    "RETURN NEW; END; $$ LANGUAGE plpgsql",
    "CREATE OR REPLACE FUNCTION "
    "research.validate_paper_validation_audit_link() "
    "RETURNS trigger AS $$ DECLARE "
    "current research.paper_validation_state_transitions%ROWTYPE; "
    "BEGIN PERFORM pg_advisory_xact_lock(hashtextextended(NEW.validation_id, 0)); "
    "SELECT * INTO current FROM research.paper_validation_state_transitions "
    "WHERE validation_id = NEW.validation_id ORDER BY sequence DESC LIMIT 1; "
    "IF NOT FOUND OR NEW.validation_version <> current.validation_version "
    "OR NEW.experiment_id <> current.experiment_id "
    "OR NEW.strategy_version_id <> current.strategy_version_id "
    "OR NEW.cohort_id <> current.cohort_id "
    "OR NEW.experiment_hash <> current.experiment_hash "
    "OR NEW.cohort_hash <> current.cohort_hash "
    "OR NEW.strategy_hash <> current.strategy_hash "
    "OR NEW.config_hash <> current.config_hash "
    "OR NEW.policy_hash <> current.policy_hash "
    "OR NEW.input_hash <> current.input_hash THEN RAISE EXCEPTION "
    "'paper validation audit stream identity mismatch for %', NEW.validation_id "
    "USING ERRCODE = 'integrity_constraint_violation'; END IF; "
    "RETURN NEW; END; $$ LANGUAGE plpgsql",
    "DROP TRIGGER IF EXISTS trg_paper_validation_transitions_experiment_identity "
    "ON research.paper_validation_state_transitions",
    "CREATE TRIGGER trg_paper_validation_transitions_experiment_identity "
    "BEFORE INSERT ON research.paper_validation_state_transitions "
    "FOR EACH ROW EXECUTE FUNCTION "
    "research.validate_paper_validation_experiment_identity()",
    "DROP TRIGGER IF EXISTS trg_paper_validation_transitions_history "
    "ON research.paper_validation_state_transitions",
    "CREATE TRIGGER trg_paper_validation_transitions_history "
    "BEFORE INSERT ON research.paper_validation_state_transitions "
    "FOR EACH ROW EXECUTE FUNCTION "
    "research.validate_paper_validation_transition_history()",
    "DROP TRIGGER IF EXISTS trg_paper_validation_transitions_immutable "
    "ON research.paper_validation_state_transitions",
    "CREATE TRIGGER trg_paper_validation_transitions_immutable "
    "BEFORE UPDATE OR DELETE ON research.paper_validation_state_transitions "
    "FOR EACH ROW EXECUTE FUNCTION "
    "research.reject_paper_validation_audit_mutation()",
    "DROP TRIGGER IF EXISTS trg_paper_validation_transitions_truncate_immutable "
    "ON research.paper_validation_state_transitions",
    "CREATE TRIGGER trg_paper_validation_transitions_truncate_immutable "
    "BEFORE TRUNCATE ON research.paper_validation_state_transitions "
    "FOR EACH STATEMENT EXECUTE FUNCTION "
    "research.reject_paper_validation_audit_mutation()",
    "DROP TRIGGER IF EXISTS trg_paper_validation_hypotheses_audit_link "
    "ON research.strategy_hypothesis_drafts",
    "CREATE TRIGGER trg_paper_validation_hypotheses_audit_link "
    "BEFORE INSERT ON research.strategy_hypothesis_drafts "
    "FOR EACH ROW EXECUTE FUNCTION research.validate_paper_validation_audit_link()",
    "DROP TRIGGER IF EXISTS trg_paper_validation_hypotheses_experiment_identity "
    "ON research.strategy_hypothesis_drafts",
    "CREATE TRIGGER trg_paper_validation_hypotheses_experiment_identity "
    "BEFORE INSERT ON research.strategy_hypothesis_drafts "
    "FOR EACH ROW EXECUTE FUNCTION "
    "research.validate_paper_validation_experiment_identity()",
    "DROP TRIGGER IF EXISTS trg_paper_validation_hypotheses_immutable "
    "ON research.strategy_hypothesis_drafts",
    "CREATE TRIGGER trg_paper_validation_hypotheses_immutable "
    "BEFORE UPDATE OR DELETE ON research.strategy_hypothesis_drafts "
    "FOR EACH ROW EXECUTE FUNCTION "
    "research.reject_paper_validation_audit_mutation()",
    "DROP TRIGGER IF EXISTS trg_paper_validation_hypotheses_truncate_immutable "
    "ON research.strategy_hypothesis_drafts",
    "CREATE TRIGGER trg_paper_validation_hypotheses_truncate_immutable "
    "BEFORE TRUNCATE ON research.strategy_hypothesis_drafts "
    "FOR EACH STATEMENT EXECUTE FUNCTION "
    "research.reject_paper_validation_audit_mutation()",
    "DROP TRIGGER IF EXISTS trg_paper_validation_reviews_audit_link "
    "ON research.paper_validation_postmortem_reviews",
    "CREATE TRIGGER trg_paper_validation_reviews_audit_link "
    "BEFORE INSERT ON research.paper_validation_postmortem_reviews "
    "FOR EACH ROW EXECUTE FUNCTION research.validate_paper_validation_audit_link()",
    "DROP TRIGGER IF EXISTS trg_paper_validation_reviews_experiment_identity "
    "ON research.paper_validation_postmortem_reviews",
    "CREATE TRIGGER trg_paper_validation_reviews_experiment_identity "
    "BEFORE INSERT ON research.paper_validation_postmortem_reviews "
    "FOR EACH ROW EXECUTE FUNCTION "
    "research.validate_paper_validation_experiment_identity()",
    "DROP TRIGGER IF EXISTS trg_paper_validation_reviews_immutable "
    "ON research.paper_validation_postmortem_reviews",
    "CREATE TRIGGER trg_paper_validation_reviews_immutable "
    "BEFORE UPDATE OR DELETE ON research.paper_validation_postmortem_reviews "
    "FOR EACH ROW EXECUTE FUNCTION "
    "research.reject_paper_validation_audit_mutation()",
    "DROP TRIGGER IF EXISTS trg_paper_validation_reviews_truncate_immutable "
    "ON research.paper_validation_postmortem_reviews",
    "CREATE TRIGGER trg_paper_validation_reviews_truncate_immutable "
    "BEFORE TRUNCATE ON research.paper_validation_postmortem_reviews "
    "FOR EACH STATEMENT EXECUTE FUNCTION "
    "research.reject_paper_validation_audit_mutation()",
    # ---- ROB-844: binance_demo_order_ledger root-exposure + broker-ack partial
    # uniqueness (mirrors migration 20260713_rob844_*). create_all skips these on
    # a persistent DB where the table already exists, so mirror them here.
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_binance_demo_ledger_open_root "
    "ON binance_demo_order_ledger (product, instrument_id) "
    "WHERE parent_client_order_id IS NULL "
    "AND lifecycle_state IN "
    "('planned','previewed','validated','submitted','filled','anomaly')",
    ROB844_ACK_INDEX_REFRESH_DDL,
    ROB844_ACK_INDEX_CREATE_DDL,
    # ---- ROB-878: retrospective action write-fence trigger + singleton ----
    "ALTER TABLE review.trade_retrospective_actions "
    "ALTER COLUMN id SET DEFAULT gen_random_uuid()",
    "ALTER TABLE review.trade_retrospective_actions "
    "ALTER COLUMN status_source TYPE VARCHAR(32)",
    # Shadow mode permits all legacy writes; canonical mode rejects direct
    # next_actions changes unless the GUC projection-writer marker is set.
    "CREATE OR REPLACE FUNCTION "
    "review.guard_trade_retrospective_next_actions() "
    "RETURNS trigger AS $$ DECLARE ctrl_mode TEXT; writer_marker TEXT; "
    "BEGIN "
    "SELECT mode INTO ctrl_mode "
    "FROM review.trade_retrospective_action_control WHERE id = 1; "
    "IF ctrl_mode IS NULL THEN "
    "RAISE EXCEPTION "
    "'retrospective action control row is missing; writes fail closed' "
    "USING ERRCODE = 'restrict_violation'; "
    "ELSIF ctrl_mode = 'shadow' THEN "
    "RETURN NEW; "
    "ELSIF ctrl_mode <> 'canonical' THEN "
    "RAISE EXCEPTION "
    "'retrospective action control mode \"%\" is invalid; writes fail closed', "
    "ctrl_mode USING ERRCODE = 'restrict_violation'; "
    "END IF; "
    "writer_marker := current_setting("
    "'app.retrospective_action_projection_writer', true); "
    "IF writer_marker IS NULL OR writer_marker <> 'v1' THEN "
    "IF TG_OP = 'INSERT' THEN "
    "IF NEW.next_actions IS NOT NULL THEN "
    "RAISE EXCEPTION "
    "'canonical mode: direct next_actions insert rejected; "
    "use the action repository' USING ERRCODE = 'restrict_violation'; "
    "END IF; "
    "ELSE "
    "IF NEW.next_actions IS DISTINCT FROM OLD.next_actions THEN "
    "RAISE EXCEPTION "
    "'canonical mode: direct next_actions update rejected; "
    "use the action repository' USING ERRCODE = 'restrict_violation'; "
    "END IF; "
    "END IF; "
    "END IF; "
    "RETURN NEW; "
    "END; $$ LANGUAGE plpgsql",
    "DROP TRIGGER IF EXISTS trg_trade_retrospective_next_actions_fence "
    "ON review.trade_retrospectives",
    "CREATE TRIGGER trg_trade_retrospective_next_actions_fence "
    "BEFORE INSERT OR UPDATE ON review.trade_retrospectives "
    "FOR EACH ROW EXECUTE FUNCTION "
    "review.guard_trade_retrospective_next_actions()",
    "INSERT INTO review.trade_retrospective_action_control (id, mode) "
    "VALUES (1, 'shadow') "
    "ON CONFLICT (id) DO NOTHING",
    # ---- ROB-1292: external cash declaration append-only + correction scope.
    # The ORM table is created by create_all; these trigger functions are
    # non-ORM DDL mirroring alembic/versions/20260815_external_cash.py.
    """
    CREATE OR REPLACE FUNCTION review.validate_external_cash_correction()
    RETURNS trigger AS $$
    DECLARE
        previous review.external_cash_declarations%ROWTYPE;
    BEGIN
        IF NEW.supersedes_declaration_id IS NULL THEN
            RETURN NEW;
        END IF;
        IF NEW.supersedes_declaration_id = NEW.declaration_id THEN
            RAISE EXCEPTION 'external cash declaration cannot supersede itself'
                USING ERRCODE = 'check_violation';
        END IF;
        SELECT * INTO previous
          FROM review.external_cash_declarations
         WHERE declaration_id = NEW.supersedes_declaration_id
         FOR SHARE;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'superseded external cash declaration is missing'
                USING ERRCODE = 'foreign_key_violation';
        END IF;
        IF previous.owner_user_id IS DISTINCT FROM NEW.owner_user_id
           OR previous.location_key IS DISTINCT FROM NEW.location_key
           OR previous.currency IS DISTINCT FROM NEW.currency THEN
            RAISE EXCEPTION 'external cash correction scope mismatch'
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END;
    $$ LANGUAGE plpgsql
    """,
    """
    CREATE OR REPLACE FUNCTION review.reject_external_cash_mutation()
    RETURNS trigger AS $$
    BEGIN
        RAISE EXCEPTION
            'review.external_cash_declarations is append-only; % rejected',
            TG_OP USING ERRCODE = 'restrict_violation';
    END;
    $$ LANGUAGE plpgsql
    """,
    "DROP TRIGGER IF EXISTS trg_external_cash_correction_scope "
    "ON review.external_cash_declarations",
    "CREATE TRIGGER trg_external_cash_correction_scope "
    "BEFORE INSERT ON review.external_cash_declarations "
    "FOR EACH ROW EXECUTE FUNCTION review.validate_external_cash_correction()",
    "DROP TRIGGER IF EXISTS trg_external_cash_append_only "
    "ON review.external_cash_declarations",
    "CREATE TRIGGER trg_external_cash_append_only "
    "BEFORE UPDATE OR DELETE ON review.external_cash_declarations "
    "FOR EACH ROW EXECUTE FUNCTION review.reject_external_cash_mutation()",
    "DROP TRIGGER IF EXISTS trg_external_cash_truncate_append_only "
    "ON review.external_cash_declarations",
    "CREATE TRIGGER trg_external_cash_truncate_append_only "
    "BEFORE TRUNCATE ON review.external_cash_declarations "
    "FOR EACH STATEMENT EXECUTE FUNCTION review.reject_external_cash_mutation()",
    # ---- §140 prospective: screener pick log append-only (table via create_all).
    """
    CREATE OR REPLACE FUNCTION review.reject_screener_pick_log_mutation()
    RETURNS trigger AS $$
    BEGIN
        RAISE EXCEPTION 'review.screener_pick_log is append-only; % rejected',
            TG_OP USING ERRCODE = 'restrict_violation';
    END;
    $$ LANGUAGE plpgsql
    """,
    "DROP TRIGGER IF EXISTS trg_screener_pick_log_append_only "
    "ON review.screener_pick_log",
    "CREATE TRIGGER trg_screener_pick_log_append_only "
    "BEFORE UPDATE OR DELETE ON review.screener_pick_log "
    "FOR EACH ROW EXECUTE FUNCTION review.reject_screener_pick_log_mutation()",
    # ---- ROB-1331 Q6 collection activation epoch (table via create_all).
    """
    CREATE OR REPLACE FUNCTION review.reject_buy_gate_ab_epoch_mutation()
    RETURNS trigger AS $$
    BEGIN
        RAISE EXCEPTION
            'review.buy_gate_ab_collection_epoch is immutable; % rejected',
            TG_OP USING ERRCODE = 'restrict_violation';
    END;
    $$ LANGUAGE plpgsql
    """,
    "DROP TRIGGER IF EXISTS trg_buy_gate_ab_collection_epoch_immutable "
    "ON review.buy_gate_ab_collection_epoch",
    "CREATE TRIGGER trg_buy_gate_ab_collection_epoch_immutable "
    "BEFORE UPDATE OR DELETE ON review.buy_gate_ab_collection_epoch "
    "FOR EACH ROW EXECUTE FUNCTION review.reject_buy_gate_ab_epoch_mutation()",
    "DROP TRIGGER IF EXISTS trg_buy_gate_ab_collection_epoch_truncate_immutable "
    "ON review.buy_gate_ab_collection_epoch",
    "CREATE TRIGGER trg_buy_gate_ab_collection_epoch_truncate_immutable "
    "BEFORE TRUNCATE ON review.buy_gate_ab_collection_epoch "
    "FOR EACH STATEMENT EXECUTE FUNCTION "
    "review.reject_buy_gate_ab_epoch_mutation()",
    # ---- ROB-1340 authority attempt/cessation evidence (tables via create_all).
    """
    CREATE OR REPLACE FUNCTION review.reject_kiwoom_authority_evidence_mutation()
    RETURNS trigger AS $$
    BEGIN
        RAISE EXCEPTION 'review.% is append-only; % rejected',
            TG_TABLE_NAME, TG_OP USING ERRCODE = 'restrict_violation';
    END;
    $$ LANGUAGE plpgsql
    """,
    "DROP TRIGGER IF EXISTS trg_kiwoom_authority_attempts_immutable "
    "ON review.kiwoom_authority_attempts",
    "CREATE TRIGGER trg_kiwoom_authority_attempts_immutable "
    "BEFORE UPDATE OR DELETE ON review.kiwoom_authority_attempts "
    "FOR EACH ROW EXECUTE FUNCTION "
    "review.reject_kiwoom_authority_evidence_mutation()",
    "DROP TRIGGER IF EXISTS trg_kiwoom_authority_attempts_truncate_immutable "
    "ON review.kiwoom_authority_attempts",
    "CREATE TRIGGER trg_kiwoom_authority_attempts_truncate_immutable "
    "BEFORE TRUNCATE ON review.kiwoom_authority_attempts "
    "FOR EACH STATEMENT EXECUTE FUNCTION "
    "review.reject_kiwoom_authority_evidence_mutation()",
    "DROP TRIGGER IF EXISTS trg_kiwoom_authority_cessation_receipts_immutable "
    "ON review.kiwoom_authority_cessation_receipts",
    "CREATE TRIGGER trg_kiwoom_authority_cessation_receipts_immutable "
    "BEFORE UPDATE OR DELETE ON review.kiwoom_authority_cessation_receipts "
    "FOR EACH ROW EXECUTE FUNCTION "
    "review.reject_kiwoom_authority_evidence_mutation()",
    "DROP TRIGGER IF EXISTS "
    "trg_kiwoom_authority_cessation_receipts_truncate_immutable "
    "ON review.kiwoom_authority_cessation_receipts",
    "CREATE TRIGGER "
    "trg_kiwoom_authority_cessation_receipts_truncate_immutable "
    "BEFORE TRUNCATE ON review.kiwoom_authority_cessation_receipts "
    "FOR EACH STATEMENT EXECUTE FUNCTION "
    "review.reject_kiwoom_authority_evidence_mutation()",
    # ---- ROB-1351 lifecycle evidence (tables via create_all).
    """
    CREATE OR REPLACE FUNCTION review.reject_buy_gate_ab_lifecycle_mutation()
    RETURNS trigger AS $$
    BEGIN
        RAISE EXCEPTION 'review.% is append-only; % rejected',
            TG_TABLE_NAME, TG_OP USING ERRCODE = 'restrict_violation';
    END;
    $$ LANGUAGE plpgsql
    """,
    "DROP TRIGGER IF EXISTS trg_buy_gate_ab_experiment_termination_append_only "
    "ON review.buy_gate_ab_experiment_termination",
    "CREATE TRIGGER trg_buy_gate_ab_experiment_termination_append_only "
    "BEFORE UPDATE OR DELETE ON review.buy_gate_ab_experiment_termination "
    "FOR EACH ROW EXECUTE FUNCTION review.reject_buy_gate_ab_lifecycle_mutation()",
    "DROP TRIGGER IF EXISTS "
    "trg_buy_gate_ab_experiment_termination_truncate_append_only "
    "ON review.buy_gate_ab_experiment_termination",
    "CREATE TRIGGER trg_buy_gate_ab_experiment_termination_truncate_append_only "
    "BEFORE TRUNCATE ON review.buy_gate_ab_experiment_termination "
    "FOR EACH STATEMENT EXECUTE FUNCTION "
    "review.reject_buy_gate_ab_lifecycle_mutation()",
    "DROP TRIGGER IF EXISTS trg_buy_gate_ab_experiment_registration_append_only "
    "ON review.buy_gate_ab_experiment_registration",
    "CREATE TRIGGER trg_buy_gate_ab_experiment_registration_append_only "
    "BEFORE UPDATE OR DELETE ON review.buy_gate_ab_experiment_registration "
    "FOR EACH ROW EXECUTE FUNCTION review.reject_buy_gate_ab_lifecycle_mutation()",
    "DROP TRIGGER IF EXISTS "
    "trg_buy_gate_ab_experiment_registration_truncate_append_only "
    "ON review.buy_gate_ab_experiment_registration",
    "CREATE TRIGGER trg_buy_gate_ab_experiment_registration_truncate_append_only "
    "BEFORE TRUNCATE ON review.buy_gate_ab_experiment_registration "
    "FOR EACH STATEMENT EXECUTE FUNCTION "
    "review.reject_buy_gate_ab_lifecycle_mutation()",
    "DROP TRIGGER IF EXISTS trg_buy_gate_ab_collection_epoch_v2_append_only "
    "ON review.buy_gate_ab_collection_epoch_v2",
    "CREATE TRIGGER trg_buy_gate_ab_collection_epoch_v2_append_only "
    "BEFORE UPDATE OR DELETE ON review.buy_gate_ab_collection_epoch_v2 "
    "FOR EACH ROW EXECUTE FUNCTION review.reject_buy_gate_ab_lifecycle_mutation()",
    "DROP TRIGGER IF EXISTS "
    "trg_buy_gate_ab_collection_epoch_v2_truncate_append_only "
    "ON review.buy_gate_ab_collection_epoch_v2",
    "CREATE TRIGGER trg_buy_gate_ab_collection_epoch_v2_truncate_append_only "
    "BEFORE TRUNCATE ON review.buy_gate_ab_collection_epoch_v2 "
    "FOR EACH STATEMENT EXECUTE FUNCTION "
    "review.reject_buy_gate_ab_lifecycle_mutation()",
    # ---- ROB-691: Toss DAY-expiry terminal status + broker timestamp ----
    "ALTER TABLE review.toss_live_order_ledger "
    "ADD COLUMN IF NOT EXISTS expired_at TIMESTAMPTZ",
    # create_all renders the ORM CheckConstraint through the ck_ naming
    # convention; the alembic-era literal name is covered for DBs that were
    # migrated rather than create_all'd. The re-added constraint uses the
    # canonical ck_ spelling so migrated and create_all schemas converge.
    "ALTER TABLE review.toss_live_order_ledger "
    "DROP CONSTRAINT IF EXISTS toss_live_ledger_status",
    "ALTER TABLE review.toss_live_order_ledger "
    "DROP CONSTRAINT IF EXISTS ck_toss_live_order_ledger_toss_live_ledger_status",
    "ALTER TABLE review.toss_live_order_ledger "
    "ADD CONSTRAINT ck_toss_live_order_ledger_toss_live_ledger_status CHECK (status IN ("
    "'accepted','rejected','pending','partial','filled','cancelled',"
    "'replaced','cancel_rejected','replace_rejected','anomaly','expired'))",
    # ---- ROB-728: operator quantity-floor revision evidence (table via ORM).
    """
    CREATE OR REPLACE FUNCTION review.reject_protected_position_revision_mutation()
    RETURNS trigger AS $$
    BEGIN
        RAISE EXCEPTION 'review.protected_position_revisions is append-only; % rejected',
            TG_OP USING ERRCODE = 'restrict_violation';
    END;
    $$ LANGUAGE plpgsql
    """,
    "DROP TRIGGER IF EXISTS trg_protected_position_revisions_append_only "
    "ON review.protected_position_revisions",
    "CREATE TRIGGER trg_protected_position_revisions_append_only "
    "BEFORE UPDATE OR DELETE ON review.protected_position_revisions "
    "FOR EACH ROW EXECUTE FUNCTION review.reject_protected_position_revision_mutation()",
    "DROP TRIGGER IF EXISTS trg_protected_position_revisions_truncate_append_only "
    "ON review.protected_position_revisions",
    "CREATE TRIGGER trg_protected_position_revisions_truncate_append_only "
    "BEFORE TRUNCATE ON review.protected_position_revisions "
    "FOR EACH STATEMENT EXECUTE FUNCTION review.reject_protected_position_revision_mutation()",
    # ---- #1120: quotes:toss shadow consumer append-only records
    # (tables via create_all; mirrors 20260930_rob1120_quotes).
    """
    CREATE OR REPLACE FUNCTION review.reject_quotes_consumer_mutation()
    RETURNS trigger AS $$
    BEGIN
        RAISE EXCEPTION 'review.% is append-only; % rejected',
            TG_TABLE_NAME, TG_OP USING ERRCODE = 'restrict_violation';
    END;
    $$ LANGUAGE plpgsql
    """,
    "DROP TRIGGER IF EXISTS trg_quotes_trigger_firings_append_only "
    "ON review.quotes_trigger_firings",
    "CREATE TRIGGER trg_quotes_trigger_firings_append_only "
    "BEFORE UPDATE OR DELETE ON review.quotes_trigger_firings "
    "FOR EACH ROW EXECUTE FUNCTION review.reject_quotes_consumer_mutation()",
    "DROP TRIGGER IF EXISTS trg_quotes_trigger_firings_truncate "
    "ON review.quotes_trigger_firings",
    "CREATE TRIGGER trg_quotes_trigger_firings_truncate "
    "BEFORE TRUNCATE ON review.quotes_trigger_firings "
    "FOR EACH STATEMENT EXECUTE FUNCTION "
    "review.reject_quotes_consumer_mutation()",
    "DROP TRIGGER IF EXISTS trg_ladder_touch_events_append_only "
    "ON review.ladder_touch_events",
    "CREATE TRIGGER trg_ladder_touch_events_append_only "
    "BEFORE UPDATE OR DELETE ON review.ladder_touch_events "
    "FOR EACH ROW EXECUTE FUNCTION review.reject_quotes_consumer_mutation()",
    "DROP TRIGGER IF EXISTS trg_ladder_touch_events_truncate "
    "ON review.ladder_touch_events",
    "CREATE TRIGGER trg_ladder_touch_events_truncate "
    "BEFORE TRUNCATE ON review.ladder_touch_events "
    "FOR EACH STATEMENT EXECUTE FUNCTION "
    "review.reject_quotes_consumer_mutation()",
    # ---- #1175: execution_ledger quarantine (mirrors 20261001_t1175_ledger_quar).
    # ---- hk 4734 (3797 T-P4): broker 'kiwoom' in both execution-ledger CHECKs
    # (mirrors 20261115_hk4734_kiwoom_broker; the table itself is create_all's).
    "ALTER TABLE review.execution_ledger "
    "DROP CONSTRAINT IF EXISTS ck_execution_ledger_execution_ledger_broker",
    "ALTER TABLE review.execution_ledger "
    "DROP CONSTRAINT IF EXISTS execution_ledger_broker",
    "ALTER TABLE review.execution_ledger "
    "ADD CONSTRAINT ck_execution_ledger_execution_ledger_broker "
    "CHECK (broker IN ('kis','upbit','toss','kiwoom'))",
    "ALTER TABLE review.execution_ledger_reconcile_runs DROP CONSTRAINT IF EXISTS "
    "ck_execution_ledger_reconcile_runs_execution_ledger_runs_broker",
    "ALTER TABLE review.execution_ledger_reconcile_runs DROP CONSTRAINT IF EXISTS "
    "execution_ledger_runs_broker",
    "ALTER TABLE review.execution_ledger_reconcile_runs DROP CONSTRAINT IF EXISTS "
    "ck_execution_ledger_reconcile_runs_runs_broker",
    "ALTER TABLE review.execution_ledger_reconcile_runs ADD CONSTRAINT "
    "ck_execution_ledger_reconcile_runs_runs_broker "
    "CHECK (broker IN ('kis','upbit','kiwoom'))",
    "ALTER TABLE review.execution_ledger "
    "ADD COLUMN IF NOT EXISTS quarantined_at TIMESTAMP WITH TIME ZONE",
    "ALTER TABLE review.execution_ledger "
    "ADD COLUMN IF NOT EXISTS quarantine_reason TEXT",
    "ALTER TABLE review.execution_ledger ADD COLUMN IF NOT EXISTS quarantined_by TEXT",
    "ALTER TABLE review.execution_ledger "
    "DROP CONSTRAINT IF EXISTS ck_execution_ledger_quarantine_fields",
    "ALTER TABLE review.execution_ledger "
    "ADD CONSTRAINT ck_execution_ledger_quarantine_fields CHECK ("
    "(quarantined_at IS NULL AND quarantine_reason IS NULL "
    "AND quarantined_by IS NULL) OR "
    "(quarantined_at IS NOT NULL AND quarantine_reason IS NOT NULL "
    "AND quarantined_by IS NOT NULL AND btrim(quarantine_reason) <> '' "
    "AND btrim(quarantined_by) <> ''))",
    "ALTER TABLE review.execution_ledger "
    "DROP CONSTRAINT IF EXISTS ck_execution_ledger_quarantine_scope",
    "ALTER TABLE review.execution_ledger "
    "ADD CONSTRAINT ck_execution_ledger_quarantine_scope CHECK ("
    "quarantined_at IS NULL OR (source = 'websocket' AND broker = 'kis'))",
    """
    CREATE OR REPLACE FUNCTION review.guard_execution_ledger_quarantine()
    RETURNS trigger AS $$
    BEGIN
        IF TG_OP = 'TRUNCATE' THEN
            IF EXISTS (
                SELECT 1 FROM review.execution_ledger WHERE quarantined_at IS NOT NULL
            ) THEN
                RAISE EXCEPTION 'review.execution_ledger holds quarantined rows; TRUNCATE rejected'
                    USING ERRCODE = 'restrict_violation';
            END IF;
            RETURN NULL;
        END IF;
        IF OLD.quarantined_at IS NOT NULL THEN
            RAISE EXCEPTION 'review.execution_ledger row % is quarantined and terminal; % rejected',
                OLD.id, TG_OP USING ERRCODE = 'restrict_violation';
        END IF;
        IF TG_OP = 'DELETE' THEN
            RETURN OLD;
        END IF;
        RETURN NEW;
    END;
    $$ LANGUAGE plpgsql
    """,
    "DROP TRIGGER IF EXISTS trg_execution_ledger_quarantine_guard "
    "ON review.execution_ledger",
    "CREATE TRIGGER trg_execution_ledger_quarantine_guard "
    "BEFORE UPDATE OR DELETE ON review.execution_ledger "
    "FOR EACH ROW EXECUTE FUNCTION review.guard_execution_ledger_quarantine()",
    "DROP TRIGGER IF EXISTS trg_execution_ledger_quarantine_truncate "
    "ON review.execution_ledger",
    "CREATE TRIGGER trg_execution_ledger_quarantine_truncate "
    "BEFORE TRUNCATE ON review.execution_ledger "
    "FOR EACH STATEMENT EXECUTE FUNCTION "
    "review.guard_execution_ledger_quarantine()",
    """
    CREATE OR REPLACE FUNCTION
        review.reject_execution_ledger_quarantine_event_mutation()
    RETURNS trigger AS $$
    BEGIN
        RAISE EXCEPTION 'review.% is append-only; % rejected',
            TG_TABLE_NAME, TG_OP USING ERRCODE = 'restrict_violation';
    END;
    $$ LANGUAGE plpgsql
    """,
    "DROP TRIGGER IF EXISTS trg_execution_ledger_quarantine_events_append_only "
    "ON review.execution_ledger_quarantine_events",
    "CREATE TRIGGER trg_execution_ledger_quarantine_events_append_only "
    "BEFORE UPDATE OR DELETE ON review.execution_ledger_quarantine_events "
    "FOR EACH ROW EXECUTE FUNCTION "
    "review.reject_execution_ledger_quarantine_event_mutation()",
    "DROP TRIGGER IF EXISTS trg_execution_ledger_quarantine_events_truncate "
    "ON review.execution_ledger_quarantine_events",
    "CREATE TRIGGER trg_execution_ledger_quarantine_events_truncate "
    "BEFORE TRUNCATE ON review.execution_ledger_quarantine_events "
    "FOR EACH STATEMENT EXECUTE FUNCTION "
    "review.reject_execution_ledger_quarantine_event_mutation()",
    # r4 removed the tombstone; drop any copy a persistent test DB still has.
    "DROP TRIGGER IF EXISTS trg_execution_ledger_requarantine_insert "
    "ON review.execution_ledger",
    "DROP FUNCTION IF EXISTS review.requarantine_execution_ledger_insert()",
    # ---- #1250: kis_mock inference-expiry audit (mirrors 20261005_t1250_kismock_inf).
    """
CREATE OR REPLACE FUNCTION review.reject_kis_mock_inference_expiry_event_mutation()
RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'review.% is append-only; % rejected',
        TG_TABLE_NAME, TG_OP USING ERRCODE = 'restrict_violation';
END;
$$ LANGUAGE plpgsql
""",
    "DROP TRIGGER IF EXISTS trg_kis_mock_inference_expiry_events_append_only "
    "ON review.kis_mock_inference_expiry_events",
    "CREATE TRIGGER trg_kis_mock_inference_expiry_events_append_only "
    "BEFORE UPDATE OR DELETE ON review.kis_mock_inference_expiry_events "
    "FOR EACH ROW EXECUTE FUNCTION "
    "review.reject_kis_mock_inference_expiry_event_mutation()",
    "DROP TRIGGER IF EXISTS trg_kis_mock_inference_expiry_events_truncate "
    "ON review.kis_mock_inference_expiry_events",
    "CREATE TRIGGER trg_kis_mock_inference_expiry_events_truncate "
    "BEFORE TRUNCATE ON review.kis_mock_inference_expiry_events "
    "FOR EACH STATEMENT EXECUTE FUNCTION "
    "review.reject_kis_mock_inference_expiry_event_mutation()",
    """
CREATE OR REPLACE FUNCTION review.require_kis_mock_inference_close()
RETURNS trigger AS $$
DECLARE
    v_state text;
    v_detail jsonb;
BEGIN
    SELECT lifecycle_state, last_reconcile_detail INTO v_state, v_detail
      FROM review.kis_mock_order_ledger WHERE id = NEW.ledger_id;
    IF v_state IS DISTINCT FROM 'expired'
       OR v_detail->>'reason_code' IS DISTINCT FROM 'expired_inference:kis_regular_day_order_no_broker_original'
       OR v_detail->>'inference_rule' IS DISTINCT FROM 'kis_mock_regular_day_leftover_expired_inference_q46'
       OR v_detail->>'operator_decision_ref' IS DISTINCT FROM 'Q-46'
       OR v_detail->>'batch_id' IS DISTINCT FROM NEW.batch_id::text THEN
        RAISE EXCEPTION 'review.kis_mock_inference_expiry_events: ledger row % is not closed by batch %',
            NEW.ledger_id, NEW.batch_id USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql
""",
    "DROP TRIGGER IF EXISTS trg_kis_mock_inference_expiry_events_require_close "
    "ON review.kis_mock_inference_expiry_events",
    "CREATE TRIGGER trg_kis_mock_inference_expiry_events_require_close "
    "BEFORE INSERT ON review.kis_mock_inference_expiry_events "
    "FOR EACH ROW EXECUTE FUNCTION review.require_kis_mock_inference_close()",
    """
CREATE OR REPLACE FUNCTION review.kis_mock_q46_detail_has_fill(d jsonb)
RETURNS boolean AS $$
BEGIN
    -- Mirrors kis_mock_inference_expiry._detail_has_fill_evidence: unknown is
    -- never zero.
    IF d IS NULL OR jsonb_typeof(d) = 'null' THEN
        RETURN false;
    END IF;
    IF jsonb_typeof(d) <> 'object' THEN
        RETURN true;
    END IF;
    IF d->>'reason_code' IN (
        'fill_detected', 'partial_fill_detected', 'position_reconciled',
        'holdings_mismatch', 'attribution_unconfirmed'
    ) THEN
        RETURN true;
    END IF;
    IF d ? 'attributed_fill_qty' THEN
        IF jsonb_typeof(d->'attributed_fill_qty') NOT IN ('string', 'number') THEN
            RETURN true;
        END IF;
        BEGIN
            RETURN (d->>'attributed_fill_qty')::numeric <> 0;
        EXCEPTION WHEN others THEN
            RETURN true;
        END;
    END IF;
    RETURN false;
END;
$$ LANGUAGE plpgsql IMMUTABLE
""",
    # ROB-1378 body (20261016_rob1378_q46_lock supersedes the #1250 one): the
    # COMMIT-time fill gate takes the Q-46 fill-gate key exclusively.
    """
CREATE OR REPLACE FUNCTION review.require_kis_mock_inference_audit()
RETURNS trigger AS $$
DECLARE
    v_accept timestamptz;
    v_time text;
    v_stored timestamptz;
BEGIN
    IF NEW.id NOT IN (63, 64, 66, 80)
       OR NEW.lifecycle_state IS DISTINCT FROM 'expired'
       OR OLD.lifecycle_state NOT IN ('accepted', 'pending')
       OR NEW.trade_date IS DISTINCT FROM OLD.trade_date
       OR NEW.order_time IS DISTINCT FROM OLD.order_time THEN
        RAISE EXCEPTION 'review.kis_mock_order_ledger row %: Q-46 inference close outside its contract',
            NEW.id USING ERRCODE = 'check_violation';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM review.kis_mock_inference_expiry_events e
         WHERE e.ledger_id = NEW.id
           AND e.batch_id::text = NEW.last_reconcile_detail->>'batch_id'
    ) THEN
        RAISE EXCEPTION 'review.kis_mock_order_ledger row %: Q-46 inference close without its audit row',
            NEW.id USING ERRCODE = 'check_violation';
    END IF;
    IF (
        SELECT count(*) FROM review.kis_mock_inference_expiry_events e
         WHERE e.batch_id::text = NEW.last_reconcile_detail->>'batch_id'
    ) <> 4 THEN
        RAISE EXCEPTION 'review.kis_mock_order_ledger row %: Q-46 inference close is not a four-row batch',
            NEW.id USING ERRCODE = 'check_violation';
    END IF;
    -- The fill cutoff comes from the ledger row itself (send-day KST date +
    -- broker ord_tmd, as kis_leftover_inference.resolve_accept_at), never from
    -- the stored detail a caller writes. A detail accept_at that differs from
    -- the row's own instant is refused.
    v_time := NEW.order_time;
    IF v_time ~ '^[0-9]{4}$' THEN
        v_time := v_time || '00';
    END IF;
    v_accept := NULL;
    IF v_time ~ '^[0-9]{6}$'
       AND substr(v_time, 1, 2)::int < 24
       AND substr(v_time, 3, 2)::int < 60
       AND substr(v_time, 5, 2)::int < 60 THEN
        v_accept := (
            (NEW.trade_date AT TIME ZONE 'Asia/Seoul')::date
            + make_time(substr(v_time, 1, 2)::int, substr(v_time, 3, 2)::int,
                        substr(v_time, 5, 2)::int)
        ) AT TIME ZONE 'Asia/Seoul';
    END IF;
    BEGIN
        v_stored := (NEW.last_reconcile_detail->>'accept_at')::timestamptz;
    EXCEPTION WHEN others THEN
        v_stored := NULL;
    END;
    IF v_accept IS NULL OR v_stored IS DISTINCT FROM v_accept THEN
        RAISE EXCEPTION 'review.kis_mock_order_ledger row %: Q-46 inference close accept instant does not match the ledger row',
            NEW.id USING ERRCODE = 'check_violation';
    END IF;
    -- Last fill gate, evaluated at COMMIT (deferred). ROB-1378: it is
    -- serialized with every kis/mock fill writer. Each writer takes the
    -- shared fill-gate lock in a BEFORE trigger
    -- (review.kis_mock_q46_fill_writer_lock) and holds it to its own
    -- transaction end; this close takes the same key exclusively first. A
    -- fill transaction already in flight therefore finishes before the
    -- checks below run, and each check takes a fresh READ COMMITTED snapshot,
    -- so it sees that fill if it committed; a fill writer arriving later
    -- blocks until this close has committed or rolled back. The fresh
    -- per-statement snapshot is what makes the wait useful, so any other
    -- isolation level is refused. Quarantined execution-ledger rows count
    -- (the safe direction).
    IF current_setting('transaction_isolation') IS DISTINCT FROM 'read committed' THEN
        RAISE EXCEPTION 'review.kis_mock_order_ledger row %: Q-46 inference close requires READ COMMITTED (got %)',
            NEW.id, current_setting('transaction_isolation') USING ERRCODE = 'check_violation';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('auto_trader:kis_mock_q46_fill_gate', 0));
    IF EXISTS (
        SELECT 1 FROM review.execution_ledger x
         WHERE x.broker = 'kis' AND x.account_mode = 'mock'
           AND (x.broker_order_id = NEW.order_no
                OR ltrim(x.broker_order_id, '0') = ltrim(NEW.order_no, '0'))
    ) OR EXISTS (
        SELECT 1 FROM review.execution_ledger x
         WHERE x.broker = 'kis' AND x.account_mode = 'mock'
           AND x.symbol = NEW.symbol AND x.filled_at >= v_accept
    ) OR EXISTS (
        SELECT 1 FROM review.kis_mock_order_ledger s
         WHERE s.id <> NEW.id
           AND (s.lifecycle_state IN ('fill', 'reconciled')
                OR review.kis_mock_q46_detail_has_fill(s.last_reconcile_detail))
           AND (
                (NEW.correlation_id IS NOT NULL
                 AND s.correlation_id = NEW.correlation_id)
                OR (s.symbol = NEW.symbol
                    AND (s.trade_date IS NULL OR s.reconciled_at IS NULL
                         OR s.trade_date >= v_accept OR s.reconciled_at >= v_accept))
           )
    ) THEN
        RAISE EXCEPTION 'review.kis_mock_order_ledger row %: fill recorded before COMMIT of the Q-46 inference close',
            NEW.id USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql
""",
    "DROP TRIGGER IF EXISTS trg_kis_mock_inference_requires_audit "
    "ON review.kis_mock_order_ledger",
    """
CREATE CONSTRAINT TRIGGER trg_kis_mock_inference_requires_audit
AFTER UPDATE ON review.kis_mock_order_ledger
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW
WHEN (
    NEW.last_reconcile_detail->>'reason_code' = 'expired_inference:kis_regular_day_order_no_broker_original'
    OR NEW.last_reconcile_detail->>'inference_rule' = 'kis_mock_regular_day_leftover_expired_inference_q46'
)
EXECUTE FUNCTION review.require_kis_mock_inference_audit()
""",
    """
CREATE OR REPLACE FUNCTION review.guard_kis_mock_inference_closed_row()
RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'review.kis_mock_order_ledger row % is closed by the Q-46 inference and terminal; % rejected',
        OLD.id, TG_OP USING ERRCODE = 'restrict_violation';
END;
$$ LANGUAGE plpgsql
""",
    "DROP TRIGGER IF EXISTS trg_kis_mock_inference_closed_row_terminal "
    "ON review.kis_mock_order_ledger",
    """
CREATE TRIGGER trg_kis_mock_inference_closed_row_terminal
BEFORE UPDATE OR DELETE ON review.kis_mock_order_ledger
FOR EACH ROW
WHEN (
    OLD.last_reconcile_detail->>'reason_code' = 'expired_inference:kis_regular_day_order_no_broker_original'
    OR OLD.last_reconcile_detail->>'inference_rule' = 'kis_mock_regular_day_leftover_expired_inference_q46'
)
EXECUTE FUNCTION review.guard_kis_mock_inference_closed_row()
""",
    # ---- ROB-1378: kis/mock fill writers take the Q-46 fill-gate key shared
    # (mirrors 20261016_rob1378_q46_lock).
    """
CREATE OR REPLACE FUNCTION review.kis_mock_q46_fill_writer_lock()
RETURNS trigger AS $$
BEGIN
    -- ROB-1378: shared side of the Q-46 fill-gate lock, held to the end of
    -- the writing transaction. Never refuses or changes the row.
    PERFORM pg_advisory_xact_lock_shared(
        hashtextextended('auto_trader:kis_mock_q46_fill_gate', 0));
    RETURN NEW;
END;
$$ LANGUAGE plpgsql
""",
    "DROP TRIGGER IF EXISTS trg_execution_ledger_kis_mock_q46_fill_lock "
    "ON review.execution_ledger",
    """
CREATE TRIGGER trg_execution_ledger_kis_mock_q46_fill_lock
BEFORE INSERT OR UPDATE ON review.execution_ledger
FOR EACH ROW
WHEN (NEW.broker = 'kis' AND NEW.account_mode = 'mock')
EXECUTE FUNCTION review.kis_mock_q46_fill_writer_lock()
""",
    "DROP TRIGGER IF EXISTS trg_kis_mock_order_ledger_q46_fill_lock "
    "ON review.kis_mock_order_ledger",
    """
CREATE TRIGGER trg_kis_mock_order_ledger_q46_fill_lock
BEFORE INSERT OR UPDATE ON review.kis_mock_order_ledger
FOR EACH ROW
EXECUTE FUNCTION review.kis_mock_q46_fill_writer_lock()
""",
    # ---- hk 4282/4617: flow confirmations and their revocations have no ORM
    # model, so create_all never makes them. Mirror their table/trigger DDL from
    # alembic/versions/20261113_hk4282_flow_confirmations.py plus the shared
    # immutable function from 20261110_hk3800_account_value.py.
    """
CREATE TABLE IF NOT EXISTS review.account_flow_confirmations (
    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    account TEXT NOT NULL,
    start_day DATE NOT NULL,
    end_day DATE NOT NULL CHECK (end_day >= start_day),
    confirmed_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    confirmed_by TEXT NOT NULL CHECK (length(trim(confirmed_by)) > 0),
    reason TEXT NOT NULL CHECK (length(trim(reason)) > 0)
)
""",
    """
CREATE OR REPLACE FUNCTION review.account_value_immutable() RETURNS trigger
LANGUAGE plpgsql AS $$ BEGIN
    RAISE EXCEPTION 'account_value_immutable';
END $$
""",
    "DROP TRIGGER IF EXISTS account_flow_confirmations_immutable "
    "ON review.account_flow_confirmations",
    "CREATE TRIGGER account_flow_confirmations_immutable "
    "BEFORE UPDATE OR DELETE OR TRUNCATE ON review.account_flow_confirmations "
    "FOR EACH STATEMENT EXECUTE FUNCTION review.account_value_immutable()",
    """
CREATE TABLE IF NOT EXISTS review.account_flow_confirmation_revocations (
    confirmation_id BIGINT PRIMARY KEY REFERENCES
        review.account_flow_confirmations(id),
    revoked_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    revoked_by TEXT NOT NULL CHECK (length(trim(revoked_by)) > 0),
    reason TEXT NOT NULL CHECK (length(trim(reason)) > 0)
)
""",
    "DROP TRIGGER IF EXISTS account_flow_confirmation_revocations_immutable "
    "ON review.account_flow_confirmation_revocations",
    "CREATE TRIGGER account_flow_confirmation_revocations_immutable "
    "BEFORE UPDATE OR DELETE OR TRUNCATE "
    "ON review.account_flow_confirmation_revocations "
    "FOR EACH STATEMENT EXECUTE FUNCTION review.account_value_immutable()",
    # at_app is a cluster-global PostgreSQL role. Each xdist worker bootstraps
    # a separate database in the same cluster, so make concurrent bootstrap
    # attempts idempotent and never drop the shared role from a test. A worker
    # that sees the role already committed gets duplicate_object; a worker that
    # raced another worker's still-uncommitted CREATE ROLE waits on the
    # pg_authid name index and then gets unique_violation. Both mean the role
    # exists.
    """
DO $$ BEGIN
    CREATE ROLE at_app NOLOGIN;
EXCEPTION WHEN duplicate_object OR unique_violation THEN
    NULL;
END $$
""",
    """
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
        GRANT USAGE ON SCHEMA review TO at_app;
        GRANT SELECT, INSERT ON review.account_flow_confirmations TO at_app;
        GRANT SELECT, INSERT
            ON review.account_flow_confirmation_revocations TO at_app;
    END IF;
END $$
""",
)


def _rob1470_sleeve_ddl() -> tuple[str, ...]:
    """ROB-1470 guard DDL, read from the production migration (one source)."""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20261102_rob1470_strategy_sleeves.py"
    )
    spec = importlib.util.spec_from_file_location("rob1470_sleeves_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return (
        "ALTER TABLE review.order_proposals ADD COLUMN IF NOT EXISTS sleeve_id "
        "BIGINT REFERENCES review.strategy_sleeves(id) ON DELETE RESTRICT",
        *module.GUARD_DDL,
    )


_DDL_STATEMENTS = _DDL_STATEMENTS + _rob1470_sleeve_ddl()


def _binance_trend_guard_ddl() -> tuple[str, ...]:
    """hk 4702 guard DDL, read from the production migration (one source)."""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20261114_hk4702_trend_state.py"
    )
    spec = importlib.util.spec_from_file_location("hk4702_trend_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return tuple(module.GUARD_DDL)


_DDL_STATEMENTS = _DDL_STATEMENTS + _binance_trend_guard_ddl()


def _mandate_model_ddl() -> tuple[str, ...]:
    """hk 5528 guard DDL, read from the production migration (one source)."""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20261120_hk5528_mandate_model.py"
    )
    spec = importlib.util.spec_from_file_location("hk5528_mandate_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return (
        "ALTER TABLE review.order_proposals ADD COLUMN IF NOT EXISTS mandate_plan_id "
        "BIGINT REFERENCES review.mandate_plans(id) ON DELETE RESTRICT",
        "ALTER TABLE review.order_proposals ADD COLUMN IF NOT EXISTS "
        "mandate_tranche_index SMALLINT",
        *module.GUARD_DDL,
    )


_DDL_STATEMENTS = _DDL_STATEMENTS + _mandate_model_ddl()


def _mandate_fence_ddl() -> tuple[str, ...]:
    """hk 5651 guard DDL, read from the production migration (one source)."""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20261120_hk5651_mandate_fence.py"
    )
    spec = importlib.util.spec_from_file_location(
        "hk5651_mandate_fence_migration", path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return tuple(module.GUARD_DDL)


_DDL_STATEMENTS = _DDL_STATEMENTS + _mandate_fence_ddl()


def _mandate_batches_ddl() -> tuple[str, ...]:
    """hk 5648 guard DDL, read from the production migration (one source)."""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20261120_hk5648_mandate_batches.py"
    )
    spec = importlib.util.spec_from_file_location("hk5648_mandate_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return (*module.COLUMN_DDL, *module.GUARD_DDL)


_DDL_STATEMENTS = _DDL_STATEMENTS + _mandate_batches_ddl()


def _sleeve_kiwoom_ddl() -> tuple[str, ...]:
    """hk 5637 CHECK DDL, read from the production migration (one source)."""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20261120_hk5637_sleeve_kiwoom.py"
    )
    spec = importlib.util.spec_from_file_location("hk5637_sleeve_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.CHECK_DDL


_DDL_STATEMENTS = _DDL_STATEMENTS + _sleeve_kiwoom_ddl()


def _sleeve_kiwoom_us_ddl() -> tuple[str, ...]:
    """hk 5421 CHECK and send-table guard DDL, read from the migration (one source)."""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20261129_hk5421_sleeve_kiwoom_us.py"
    )
    spec = importlib.util.spec_from_file_location("hk5421_sleeve_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return (*module.CHECK_DDL, *module.GUARD_DDL)


_DDL_STATEMENTS = _DDL_STATEMENTS + _sleeve_kiwoom_us_ddl()


def _hk5441_upbit_gateway_ddl() -> tuple[str, ...]:
    """hk 5441 DDL, read from the production migration (one source).

    ``create_all`` already built the new tables and columns from the models, so
    the table and column statements are no-ops on a fresh database and bring a
    persistent one up to date. The guard statements install the triggers.
    """
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20261120_hk5441_upbit_intent_gateway.py"
    )
    spec = importlib.util.spec_from_file_location("hk5441_upbit_gw_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return (
        *module.TABLE_DDL,
        *module.ALTER_DDL,
        *module.GUARD_DDL,
        *_rob1440_journal_triggers(
            path.with_name("20261101_rob1440_intent_gateway.py")
        ),
        *module.SEED_DDL,
    )


def _rob1440_journal_triggers(path) -> tuple[str, ...]:
    """The two journal triggers 20261101 created, attached to today's functions.

    hk 5441 replaces the bodies of ``execution_intents_guard`` and
    ``execution_child_requests_guard`` and leaves the triggers that call them
    alone, because production already has them. This database is built from the
    models, so nothing had created those triggers here: a test that ran before
    ``test_store_db`` installed them met no guard at all.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location("rob1440_gw_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    triggers = tuple(
        statement
        for statement in module.GUARD_DDL
        if "CREATE OR REPLACE FUNCTION" not in statement
    )
    assert len(triggers) == 4, "20261101 has a DROP and a CREATE for two triggers"
    return triggers


_DDL_STATEMENTS = _DDL_STATEMENTS + _hk5441_upbit_gateway_ddl()


def _hk6991_intent_v3_ddl() -> tuple[str, ...]:
    """hk 6991 DDL, read from the production migration (one source)."""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20261127_hk6991_intent_v3.py"
    )
    spec = importlib.util.spec_from_file_location("hk6991_intent_v3_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return (*module.ALTER_DDL, *module.GUARD_DDL)


_DDL_STATEMENTS = _DDL_STATEMENTS + _hk6991_intent_v3_ddl()


def _hk8004_level_plan_intent_ddl() -> tuple[str, ...]:
    """hk 8004 DDL, read from the production migration (one source)."""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20261202_hk8004_level_intent.py"
    )
    spec = importlib.util.spec_from_file_location(
        "hk8004_level_plan_intent_migration", path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.ALTER_DDL


_DDL_STATEMENTS = _DDL_STATEMENTS + _hk8004_level_plan_intent_ddl()


def _hk8063_level_reduce_intent_ddl() -> tuple[str, ...]:
    """hk 8063 DDL, read from the production migration (one source)."""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20261202_hk8063_level_reduce_intent.py"
    )
    spec = importlib.util.spec_from_file_location(
        "hk8063_level_reduce_intent_migration", path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.ALTER_DDL


_DDL_STATEMENTS = _DDL_STATEMENTS + _hk8063_level_reduce_intent_ddl()


def _hk8219_live_kis_intent_ddl() -> tuple[str, ...]:
    """Install the production live-KIS CHECKs and child guard."""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20261203_hk8219_kis_live_intent.py"
    )
    spec = importlib.util.spec_from_file_location("hk8219_live_kis_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return (*module.ALTER_DDL, *module.GUARD_DDL)


_DDL_STATEMENTS = _DDL_STATEMENTS + _hk8219_live_kis_intent_ddl()


def _hk8354_toss_live_intent_ddl() -> tuple[str, ...]:
    """Install the production Toss-live CHECKs and the widened child guard."""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20261204_hk8354_toss_live_intent.py"
    )
    spec = importlib.util.spec_from_file_location("hk8354_toss_live_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return (*module.ALTER_DDL, *module.GUARD_DDL)


_DDL_STATEMENTS = _DDL_STATEMENTS + _hk8354_toss_live_intent_ddl()


def _hk8288_kis_live_nxt_ddl() -> tuple[str, ...]:
    """Install the child guard that admits the KIS live NXT not_sent reasons."""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20261205_hk8288_kis_live_nxt.py"
    )
    spec = importlib.util.spec_from_file_location("hk8288_kis_live_nxt", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return tuple(module.GUARD_DDL)


_DDL_STATEMENTS = _DDL_STATEMENTS + _hk8288_kis_live_nxt_ddl()


def _hk8500_upbit_level_intent_ddl() -> tuple[str, ...]:
    """Install the production Upbit v3 shape and child guard."""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20261205_hk8500_upbit_level_intent.py"
    )
    spec = importlib.util.spec_from_file_location("hk8500_upbit_level_intent", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # create_all already made the column and the cap CHECK from the model, so
    # the bootstrap adds the column only when absent and reinstalls the CHECK.
    alter: list[str] = []
    for statement in module.ALTER_DDL:
        if "ADD COLUMN cap_remaining_quantity_decimal" in statement:
            statement = statement.replace("ADD COLUMN ", "ADD COLUMN IF NOT EXISTS ")
        elif "ADD CONSTRAINT ck_execution_intents_upbit_cap_remaining" in statement:
            alter.append(
                "ALTER TABLE review.execution_intents DROP CONSTRAINT IF EXISTS "
                "ck_execution_intents_upbit_cap_remaining"
            )
        alter.append(statement)
    return (*alter, *module.GUARD_DDL)


_DDL_STATEMENTS = _DDL_STATEMENTS + _hk8500_upbit_level_intent_ddl()


def _hk8795_alpaca_intent_ddl() -> tuple[str, ...]:
    """Install the production Alpaca paper v3 shape and child guard."""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20261212_hk8795_alpaca_intent.py"
    )
    spec = importlib.util.spec_from_file_location("hk8795_alpaca_intent", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return (*module.ALTER_DDL, module.GUARD_DDL)


_DDL_STATEMENTS = _DDL_STATEMENTS + _hk8795_alpaca_intent_ddl()


def _hk8793_binance_demo_intent_ddl() -> tuple[str, ...]:
    """Install the production Binance Spot Demo v3 shape and child guard."""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20261212_hk8793_binance_demo_intent.py"
    )
    spec = importlib.util.spec_from_file_location("hk8793_binance_demo_intent", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return (*module.ALTER_DDL, *module.GUARD_DDL)


_DDL_STATEMENTS = _DDL_STATEMENTS + _hk8793_binance_demo_intent_ddl()


# --------------------------------------------------------------------------- #
# ROB-534 — Toss symbol master columns. Conditional ALTER (per-column probe)  #
# so persistent local DBs don't take unconditional AccessExclusive locks on   #
# every hot column.                                                           #
# --------------------------------------------------------------------------- #
_ROB_534_SYMBOL_UNIVERSE_COLUMNS: tuple[
    tuple[str, tuple[tuple[str, str], ...]], ...
] = (
    (
        "kr_symbol_universe",
        (
            ("security_type", "VARCHAR(20)"),
            ("is_common_share", "BOOLEAN"),
            ("listing_status", "VARCHAR(20)"),
            ("list_date", "DATE"),
            ("delist_date", "DATE"),
            ("shares_outstanding", "NUMERIC(30, 0)"),
            ("leverage_factor", "NUMERIC(12, 6)"),
            ("krx_trading_suspended", "BOOLEAN"),
            ("nxt_trading_suspended", "BOOLEAN"),
            ("isin", "VARCHAR(20)"),
            ("toss_master_updated_at", "TIMESTAMP WITH TIME ZONE"),
        ),
    ),
    (
        "us_symbol_universe",
        (
            ("security_type", "VARCHAR(20)"),
            ("is_common_share", "BOOLEAN"),
            ("listing_status", "VARCHAR(20)"),
            ("list_date", "DATE"),
            ("delist_date", "DATE"),
            ("shares_outstanding", "NUMERIC(30, 0)"),
            ("leverage_factor", "NUMERIC(12, 6)"),
            ("isin", "VARCHAR(20)"),
            ("toss_master_updated_at", "TIMESTAMP WITH TIME ZONE"),
        ),
    ),
)


# --------------------------------------------------------------------------- #
# ROB-443 / ROB-284 / ROB-440 hot-column conditional ALTERs. They stay as    #
# code (NOT in _DDL_STATEMENTS) so the content-hash sentinel isn't disturbed #
# by transient catalogue state.                                               #
# --------------------------------------------------------------------------- #
async def _maybe_add_column(conn, table: str, column: str, ddl_type: str) -> None:
    has = (
        await conn.execute(
            text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_name = :t AND column_name = :c"
            ),
            {"t": table, "c": column},
        )
    ).first()
    if has:
        return
    await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}"))


async def _maybe_add_unique_constraint(
    conn, table: str, constraint_name: str, columns: str
) -> None:
    has = (
        await conn.execute(
            text(
                "SELECT 1 FROM pg_constraint "
                "WHERE conrelid = CAST(:relid AS regclass) "
                "AND conname = :c"
            ),
            {"relid": table, "c": constraint_name},
        )
    ).first()
    if has:
        return
    await conn.execute(
        text(f"ALTER TABLE {table} ADD CONSTRAINT {constraint_name} UNIQUE ({columns})")
    )


async def _ensure_analysis_artifacts_created_by_constraint(conn) -> None:
    constraints = await conn.execute(
        text(
            "SELECT conname, pg_get_constraintdef(oid) AS definition "
            "FROM pg_constraint "
            "WHERE conrelid = 'review.analysis_artifacts'::regclass "
            "AND conname = 'ck_analysis_artifacts_created_by' "
            "AND contype = 'c'"
        )
    )
    rows = list(constraints)
    if rows and "codex" in (rows[0][1] or ""):
        return

    await conn.execute(
        text(
            "ALTER TABLE review.analysis_artifacts "
            "DROP CONSTRAINT IF EXISTS ck_analysis_artifacts_created_by"
        )
    )
    await conn.execute(
        text(
            "ALTER TABLE review.analysis_artifacts "
            "ADD CONSTRAINT ck_analysis_artifacts_created_by "
            "CHECK (created_by IN ('claude', 'operator', 'system', 'codex'))"
        )
    )


async def _ensure_operator_session_context_created_by_constraint(conn) -> None:
    constraints = await conn.execute(
        text(
            "SELECT conname, pg_get_constraintdef(oid) AS definition "
            "FROM pg_constraint "
            "WHERE conrelid = 'review.operator_session_context'::regclass "
            "AND conname = 'ck_operator_session_context_created_by' "
            "AND contype = 'c'"
        )
    )
    rows = list(constraints)
    if rows and "fill-event-handoff" in (rows[0][1] or ""):
        return

    await conn.execute(
        text(
            "ALTER TABLE review.operator_session_context "
            "DROP CONSTRAINT IF EXISTS ck_operator_session_context_created_by"
        )
    )
    await conn.execute(
        text(
            "ALTER TABLE review.operator_session_context "
            "ADD CONSTRAINT ck_operator_session_context_created_by "
            "CHECK (created_by IN ('claude', 'operator', 'system', 'codex', 'fill-event-handoff'))"
        )
    )


async def _ensure_alpaca_paper_ledger_lifecycle_state_constraint(conn) -> None:
    constraints = await conn.execute(
        text(
            "SELECT conname, pg_get_constraintdef(oid) AS definition "
            "FROM pg_constraint "
            "WHERE conrelid = 'review.alpaca_paper_order_ledger'::regclass "
            "AND contype = 'c' "
            "AND pg_get_constraintdef(oid) LIKE '%lifecycle_state%'"
        )
    )
    rows = list(constraints)
    needs_rebuild = False
    if not rows:
        needs_rebuild = True
    else:
        for _conname, definition in rows:
            if "canceled" not in (definition or ""):
                needs_rebuild = True
                break

    if not needs_rebuild:
        return

    # Drop all existing lifecycle_state check constraints
    for conname, _definition in rows:
        await conn.execute(
            text(
                f"ALTER TABLE review.alpaca_paper_order_ledger DROP CONSTRAINT IF EXISTS {conname}"
            )
        )

    # Add the updated constraint
    await conn.execute(
        text(
            "ALTER TABLE review.alpaca_paper_order_ledger "
            "ADD CONSTRAINT alpaca_paper_ledger_lifecycle_state "
            "CHECK (lifecycle_state IN ("
            "'planned','previewed','validated','submitted','filled',"
            "'position_reconciled','sell_validated','closed','final_reconciled','anomaly',"
            "'stale_preview_cleanup_required','canceled'"
            "))"
        )
    )


async def _ensure_alpaca_paper_ledger_account_mode_constraint(conn) -> None:
    constraints = await conn.execute(
        text(
            "SELECT conname, pg_get_constraintdef(oid) AS definition "
            "FROM pg_constraint "
            "WHERE conrelid = 'review.alpaca_paper_order_ledger'::regclass "
            "AND contype = 'c' "
            "AND pg_get_constraintdef(oid) LIKE '%account_mode%'"
        )
    )
    rows = list(constraints)
    if rows and all(
        "alpaca_paper_lab" in (definition or "") for _conname, definition in rows
    ):
        return

    for conname, _definition in rows:
        await conn.execute(
            text(
                f"ALTER TABLE review.alpaca_paper_order_ledger "
                f"DROP CONSTRAINT IF EXISTS {conname}"
            )
        )
    await conn.execute(
        text(
            "ALTER TABLE review.alpaca_paper_order_ledger "
            "ADD CONSTRAINT alpaca_paper_ledger_account_mode "
            "CHECK (account_mode IN ('alpaca_paper','alpaca_paper_lab'))"
        )
    )


async def _ensure_order_proposals_account_mode_constraint(conn) -> None:
    """hk 4703: admit 'kiwoom_mock' on order_proposals in persistent test DBs.

    ``create_all`` never alters an existing table, so a persistent test database
    keeps the pre-kiwoom account_mode CHECK. Drop every account_mode CHECK on the
    table and recreate the ORM-canonical name with the full vocabulary.
    """
    constraints = await conn.execute(
        text(
            "SELECT conname, pg_get_constraintdef(oid) AS definition "
            "FROM pg_constraint "
            "WHERE conrelid = 'review.order_proposals'::regclass "
            "AND contype = 'c' "
            "AND pg_get_constraintdef(oid) LIKE '%account_mode%'"
        )
    )
    rows = list(constraints)
    if rows and all(
        "kiwoom_mock" in (definition or "") for _conname, definition in rows
    ):
        return

    for conname, _definition in rows:
        await conn.execute(
            text(
                f'ALTER TABLE review.order_proposals DROP CONSTRAINT IF EXISTS "{conname}"'
            )
        )
    await conn.execute(
        text(
            "ALTER TABLE review.order_proposals "
            "ADD CONSTRAINT ck_order_proposals_order_proposals_account_mode "
            "CHECK (account_mode IN ('kis_live','kis_mock','toss_live','upbit',"
            "'db_simulated','kiwoom_mock'))"
        )
    )


async def _assert_approval_dispatch_schema_contract(conn) -> None:
    """Fail bootstrap if a persistent table remains weaker than production."""
    column_result = await conn.execute(
        text(
            "SELECT table_name, column_name, is_nullable "
            "FROM information_schema.columns "
            "WHERE table_schema = 'review' "
            "AND table_name = 'order_proposal_approval_dispatch_attempts'"
        )
    )
    constraint_result = await conn.execute(
        text(
            "SELECT cls.relname AS table_name, con.conname, "
            "pg_get_constraintdef(con.oid) AS definition "
            "FROM pg_constraint AS con "
            "JOIN pg_class AS cls ON cls.oid = con.conrelid "
            "JOIN pg_namespace AS ns ON ns.oid = cls.relnamespace "
            "WHERE ns.nspname = 'review' "
            "AND cls.relname IN ("
            "'order_proposals',"
            "'order_proposal_approval_dispatch_attempts',"
            "'order_proposal_approval_batches'"
            ")"
        )
    )
    errors = _approval_dispatch_catalog_errors(
        columns=[
            (
                str(row._mapping["table_name"]),
                str(row._mapping["column_name"]),
                str(row._mapping["is_nullable"]),
            )
            for row in column_result
        ],
        constraints=[
            (
                str(row._mapping["table_name"]),
                str(row._mapping["conname"]),
                str(row._mapping["definition"]),
            )
            for row in constraint_result
        ],
    )
    if errors:
        raise RuntimeError(
            "approval dispatch test-schema contract mismatch: " + ",".join(errors)
        )


def _hk6586_krx_official_ddl() -> tuple[str, ...]:
    """hk 6586 insert-only guard DDL, read from the production migration (one source)."""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20261127_hk6586_krx_official_daily.py"
    )
    spec = importlib.util.spec_from_file_location("hk6586_krx_official_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.GUARD_DDL


_DDL_STATEMENTS = _DDL_STATEMENTS + _hk6586_krx_official_ddl()


def _hk8270_krx_official_completeness_ddl() -> tuple[str, ...]:
    """hk 8270 insert-only guard DDL from the production migration."""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20261203_hk8270_krx_official_completeness.py"
    )
    spec = importlib.util.spec_from_file_location(
        "hk8270_krx_official_completeness_migration", path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.GUARD_DDL


_DDL_STATEMENTS = _DDL_STATEMENTS + _hk8270_krx_official_completeness_ddl()


def _hk6409_backfill_ddl() -> tuple[str, ...]:
    """hk 6409 append-only guard DDL, read from the production migration (one source)."""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20261128_hk6409_backfill_requests.py"
    )
    spec = importlib.util.spec_from_file_location("hk6409_backfill_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.GUARD_DDL


_DDL_STATEMENTS = _DDL_STATEMENTS + _hk6409_backfill_ddl()


def _hk7288_short_credit_ddl() -> tuple[str, ...]:
    """hk 7288 insert-only guard DDL, read from the production migration (one source)."""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20261129_hk7288_short_credit.py"
    )
    spec = importlib.util.spec_from_file_location("hk7288_short_credit_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.GUARD_DDL


_DDL_STATEMENTS = _DDL_STATEMENTS + _hk7288_short_credit_ddl()


def _hk7347_krx_short_balance_ddl() -> tuple[str, ...]:
    """hk 7347 insert-only guard DDL, read from the production migration (one source)."""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20261129_hk7347_krx_short_bal.py"
    )
    spec = importlib.util.spec_from_file_location(
        "hk7347_krx_short_bal_migration", path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.GUARD_DDL


_DDL_STATEMENTS = _DDL_STATEMENTS + _hk7347_krx_short_balance_ddl()


def _hk7119_loss_freeze_ddl() -> tuple[str, ...]:
    """hk 7119 kill-row DDL, read from the production migration (one source)."""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20261128_hk7119_daily_loss_freeze.py"
    )
    spec = importlib.util.spec_from_file_location("hk7119_loss_freeze_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return tuple(
        statement
        for statement in module.UPGRADE_DDL
        if "ck_execution_account_control_account" not in statement
    )


_DDL_STATEMENTS = _DDL_STATEMENTS + _hk7119_loss_freeze_ddl()


def _hk7456_shadow_ddl() -> tuple[str, ...]:
    """The tables come from ORM metadata. Install the production guards and seed."""
    from pathlib import Path
    from runpy import run_path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20261130_hk7456_kis_us_day_shadow.py"
    )
    return tuple(run_path(str(path))["BOOTSTRAP_DDL"])


_DDL_STATEMENTS = _DDL_STATEMENTS + _hk7456_shadow_ddl()


def _hk7095_daily_receipt_ddl() -> tuple[str, ...]:
    """hk 7095 receipt columns, revision tables and guards (one source: migration)."""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20261129_hk7095_daily_candle_receipts.py"
    )
    spec = importlib.util.spec_from_file_location("hk7095_receipt_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.COLUMN_DDL + module.TABLE_DDL + module.GUARD_DDL


_DDL_STATEMENTS = _DDL_STATEMENTS + _hk7095_daily_receipt_ddl()

# hk 9519: additive ORM column for legacy stop-fill cooldown fallback.
_DDL_STATEMENTS = _DDL_STATEMENTS + (
    "ALTER TABLE review.mock_strategy_orders ADD COLUMN IF NOT EXISTS "
    "updated_at TIMESTAMPTZ NOT NULL DEFAULT now()",
)


_INTENT_CHECK_STATEMENT = re.compile(
    r"ALTER TABLE review\.execution_intents "
    r"(DROP CONSTRAINT IF EXISTS|ADD CONSTRAINT) (ck_\w+)\b"
)


def _each_intent_check_once(statements: tuple[str, ...]) -> tuple[str, ...]:
    """Keep only the last ``DROP``/``ADD`` of every ``review.execution_intents`` CHECK.

    hk 5441, hk 6991, hk 8004 and hk 8063 each redefine the same intent CHECKs, and
    ``ADD CONSTRAINT ... CHECK`` validates the rows already stored. Replaying the
    generations in order would put an older, narrower definition in front of
    the final one: a database that already holds a v3 intent fails
    ``schema_version IN (1, 2)`` before hk 6991 widens it, one that holds a
    level plan intent fails the daily-plan-only v3 shape before hk 8004 replaces it,
    and one that holds a reduce intent fails the buy-only level plan shape before
    hk 8063 replaces it.
    The final definition is the only one that has to run. Every other statement,
    the CHECKs only one migration defines and the order, is unchanged.
    """
    last_add: dict[str, int] = {}
    for index, statement in enumerate(statements):
        match = _INTENT_CHECK_STATEMENT.match(statement)
        if match and match.group(1) == "ADD CONSTRAINT":
            last_add[match.group(2)] = index
    first_kept: dict[str, int] = {}
    for name, add_index in last_add.items():
        # ``_swap_check`` drops the name right before it adds it: keep that pair.
        first_kept[name] = add_index
        for index in range(add_index - 1, -1, -1):
            match = _INTENT_CHECK_STATEMENT.match(statements[index])
            if match and match.group(2) == name:
                if match.group(1) == "DROP CONSTRAINT IF EXISTS":
                    first_kept[name] = index
                break
    return tuple(
        statement
        for index, statement in enumerate(statements)
        if not (
            (match := _INTENT_CHECK_STATEMENT.match(statement))
            and match.group(2) in last_add
            and index < first_kept[match.group(2)]
        )
    )


def installable_ddl() -> tuple[str, ...]:
    """What ``apply_test_schema`` runs and ``schema_content_hash`` hashes.

    ``_DDL_STATEMENTS`` is the raw accumulation (statements are appended after this
    function is defined); the superseded intent CHECK replays are left out here, at
    the one place both readers share.
    """
    return _each_intent_check_once(_DDL_STATEMENTS)


def schema_content_hash() -> str:
    """SHA256 hex of the bootstrap version + the DDL tuple.

    Bumping ``SCHEMA_BOOTSTRAP_VERSION`` (or appending to ``_DDL_STATEMENTS``)
    changes the sentinel hash so a persistent local DB re-bootstraps exactly
    once.
    """
    payload = f"{SCHEMA_BOOTSTRAP_VERSION}\n" + "\n".join(installable_ddl())
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def metadata_tables_without_decision_evidence():
    """Leave decision tables and their append-only triggers to Alembic."""
    from app.models.base import Base

    decision_tables = {"review.decision_evidence", "review.decision_reference_prices"}
    return [
        table
        for table in Base.metadata.tables.values()
        if table.key not in decision_tables
    ]


async def apply_test_schema(conn) -> None:
    """Create schemas + all ORM tables + apply the idempotent DDL union.

    ``conn`` is an AsyncConnection already inside a transaction (the caller
    wraps it in ``engine.begin()``). Idempotent: safe to run on both a fresh
    and a persistent DB.
    """
    import app.models  # noqa: F401  (register all ORM tables)
    import app.models.market_events  # noqa: F401
    from app.models.base import Base

    for schema in ("paper", "research", "review"):
        await conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {schema}"))

    # ROB-284 — drop the legacy crypto_candles_1d shape BEFORE create_all so
    # Base.metadata rebuilds it from the new ORM model within this same barrier
    # run. (The barrier applies the schema exactly once; if the drop ran after
    # create_all the table would be left missing until the next hash change.)
    legacy_has_symbol = (
        await conn.execute(
            text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_name = 'crypto_candles_1d' "
                "AND column_name = 'symbol'"
            )
        )
    ).first()
    if legacy_has_symbol:
        await conn.execute(
            text("DROP TABLE IF EXISTS public.crypto_candles_1d CASCADE")
        )

    await _rebuild_legacy_paper_cohort_schema(conn)
    await _rebuild_legacy_paper_evaluation_schema(conn)
    await _ensure_evaluation_assignment_identity_index(conn)
    await conn.run_sync(
        Base.metadata.create_all, tables=metadata_tables_without_decision_evidence()
    )

    def install_snapshot_date_guard(sync_conn):
        import importlib.util
        from pathlib import Path

        from alembic.migration import MigrationContext
        from alembic.operations import Operations

        path = (
            Path(__file__).resolve().parents[1]
            / "alembic/versions/20261215_hk9058_barlab_snap_grants.py"
        )
        spec = importlib.util.spec_from_file_location("hk9058_snapshot_grants", path)
        assert spec is not None and spec.loader is not None
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        with Operations.context(MigrationContext.configure(sync_conn)):
            migration.install_snapshot_date_guard()

    await conn.run_sync(install_snapshot_date_guard)

    # Install the actual decision migrations so proposal tests also exercise
    # the trigger, grant, and related table DDL.
    def install_decision_schema(sync_conn):
        import importlib.util
        from pathlib import Path

        from alembic.migration import MigrationContext
        from alembic.operations import Operations

        versions = Path(__file__).resolve().parents[1] / "alembic/versions"
        with Operations.context(MigrationContext.configure(sync_conn)):
            for filename, probe in (
                (
                    "20261112_hk4182_decision_evidence.py",
                    "SELECT to_regclass('review.decision_evidence') IS NOT NULL",
                ),
                (
                    "20261112_hk4184_proposal_decision.py",
                    "SELECT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'fk_order_proposals_decision_id' AND conrelid = 'review.order_proposals'::regclass)",
                ),
            ):
                present = sync_conn.execute(text(probe)).scalar()
                if present and "4182" in filename:
                    continue
                spec = importlib.util.spec_from_file_location(
                    filename, versions / filename
                )
                assert spec is not None and spec.loader is not None
                migration = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(migration)
                if present:
                    for statement in migration.NUMERIC_EXPANSIONS:
                        sync_conn.execute(text(statement))
                else:
                    migration.upgrade()

    await conn.run_sync(install_decision_schema)

    def install_daily_indicator_schema(sync_conn):
        import importlib.util
        from pathlib import Path

        from alembic.migration import MigrationContext
        from alembic.operations import Operations

        versions = Path(__file__).resolve().parents[1] / "alembic/versions"
        with Operations.context(MigrationContext.configure(sync_conn)):
            for filename, probe in (
                (
                    "20261211_hk8738_daily_indicators.py",
                    "SELECT to_regclass('public.daily_indicators') IS NOT NULL",
                ),
                (
                    "20261211_hk8739_indicator_numeric.py",
                    "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND table_name = 'daily_indicators' "
                    "AND column_name = 'rsi_input_fingerprint')",
                ),
            ):
                if sync_conn.scalar(text(probe)):
                    continue
                spec = importlib.util.spec_from_file_location(
                    filename, versions / filename
                )
                assert spec is not None and spec.loader is not None
                migration = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(migration)
                migration.upgrade()

    await conn.run_sync(install_daily_indicator_schema)

    # --- conditional "only when genuinely missing" probes (per-table catalog
    # probes that don't take AccessExclusive unless the column is genuinely
    # absent) -- kept as code, NOT in _DDL_STATEMENTS.

    # ROB-440 — high_52w_date on market_valuation_snapshots
    await _maybe_add_column(conn, "market_valuation_snapshots", "high_52w_date", "DATE")

    # ROB-443 — funding_rate / OI / long-short on crypto screener snapshots
    await _maybe_add_column(
        conn,
        "invest_crypto_screener_snapshots",
        "funding_rate",
        "NUMERIC(12, 8)",
    )

    await _maybe_add_column(
        conn,
        "invest_crypto_screener_snapshots",
        "open_interest_usd",
        "NUMERIC(28, 2)",
    )

    await _maybe_add_column(
        conn,
        "invest_crypto_screener_snapshots",
        "oi_change_24h",
        "NUMERIC(10, 4)",
    )
    await _maybe_add_column(
        conn,
        "invest_crypto_screener_snapshots",
        "long_short_account_ratio",
        "NUMERIC(10, 4)",
    )
    # ROB-534 — symbol master columns
    for table, cols in _ROB_534_SYMBOL_UNIVERSE_COLUMNS:
        for col_name, col_type in cols:
            await _maybe_add_column(conn, table, col_name, col_type)

    # --- conditional CHECK refreshers (drop+recreate depending on catalogue) ---

    # Rebuild market_valuation_snapshots UNIQUE only if it's truly missing —
    # ADD CONSTRAINT has no IF NOT EXISTS so we probe pg_constraint first.
    await _maybe_add_unique_constraint(
        conn,
        "market_valuation_snapshots",
        "uq_market_valuation_snapshots_market_symbol_date_source",
        "market, symbol, snapshot_date, source",
    )

    await _ensure_market_valuation_source_constraint(conn)
    await _ensure_investment_snapshot_kind_constraint(conn)
    await _ensure_trade_forecast_status_constraint(conn)
    await _ensure_analysis_artifacts_created_by_constraint(conn)
    await _ensure_operator_session_context_created_by_constraint(conn)
    await _ensure_alpaca_paper_ledger_lifecycle_state_constraint(conn)
    await _ensure_alpaca_paper_ledger_account_mode_constraint(conn)
    await _ensure_order_proposals_account_mode_constraint(conn)

    for stmt in installable_ddl():
        await conn.execute(text(stmt))
    await _assert_approval_dispatch_schema_contract(conn)


def _hk7302_krx_short_ddl() -> tuple[str, ...]:
    """hk 7302 insert-only guard DDL, read from the production migration (one source)."""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20261129_hk7302_krx_short_daily.py"
    )
    spec = importlib.util.spec_from_file_location("hk7302_krx_short_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.GUARD_DDL


_DDL_STATEMENTS = _DDL_STATEMENTS + _hk7302_krx_short_ddl()


def _hk8035_kr_program_ddl() -> tuple[str, ...]:
    """hk 8035 insert-only guard DDL, read from the production migration (one source)."""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20261202_hk8035_kr_program_trading.py"
    )
    spec = importlib.util.spec_from_file_location("hk8035_kr_program_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.GUARD_DDL


_DDL_STATEMENTS = _DDL_STATEMENTS + _hk8035_kr_program_ddl()


def _hk7356_upbit_exec_candidates_ddl() -> tuple[str, ...]:
    """hk 7356 insert-only guard DDL, read from the production migration (one source)."""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20261129_hk7356_upbit_exec_candidates.py"
    )
    spec = importlib.util.spec_from_file_location("hk7356_upbit_exec_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.GUARD_DDL


_DDL_STATEMENTS = _DDL_STATEMENTS + _hk7356_upbit_exec_candidates_ddl()


def _hk7369_usdm_income_ddl() -> tuple[str, ...]:
    """hk 7369 insert-only guard DDL, read from the production migration (one source)."""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20261129_hk7369_usdm_income.py"
    )
    spec = importlib.util.spec_from_file_location("hk7369_usdm_income_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.GUARD_DDL


_DDL_STATEMENTS = _DDL_STATEMENTS + _hk7369_usdm_income_ddl()


def _hk7464_level_plans_ddl() -> tuple[str, ...]:
    """hk 7464 insert-only guard DDL, read from the production migration (one source)."""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20261130_hk7464_level_plans.py"
    )
    spec = importlib.util.spec_from_file_location("hk7464_level_plans_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.GUARD_DDL


_DDL_STATEMENTS = _DDL_STATEMENTS + _hk7464_level_plans_ddl()


def _hk7857_toss_ai_signals_ddl() -> tuple[str, ...]:
    """hk 7857 insert-only guard DDL, read from the production migration (one source)."""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20261201_hk7857_toss_ai_signals.py"
    )
    spec = importlib.util.spec_from_file_location("hk7857_toss_ai_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.GUARD_DDL


_DDL_STATEMENTS = _DDL_STATEMENTS + _hk7857_toss_ai_signals_ddl()


def _hk8200_kofia_freesis_ddl() -> tuple[str, ...]:
    """hk 8200 insert-only guard DDL, read from the production migration (one source)."""
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20261203_hk8200_kofia_freesis.py"
    )
    spec = importlib.util.spec_from_file_location(
        "hk8200_kofia_freesis_migration", path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.GUARD_DDL


_DDL_STATEMENTS = _DDL_STATEMENTS + _hk8200_kofia_freesis_ddl()


def _hk8730_financial_data_ddl() -> tuple[str, ...]:
    """hk 8730 guard function and triggers, read from the production migration.

    The migration holds only literal ``op.execute`` calls (the expand-contract lint
    allows nothing else), so its upgrade is run against a recorder and the function
    and trigger statements are kept; the tables themselves come from ``create_all``.
    """
    import importlib.util
    import re
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/20261211_hk8730_financial_data.py"
    )
    spec = importlib.util.spec_from_file_location(
        "hk8730_financial_data_migration", path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    recorded: list[str] = []
    original = module.op.execute
    module.op.execute = lambda statement, *args, **kwargs: recorded.append(
        str(statement)
    )
    try:
        module.upgrade()
    finally:
        module.op.execute = original
    # A persistent test DB bootstrapped before the review round already has the table
    # without this column; create_all does not add columns to an existing table.
    statements: list[str] = [
        "ALTER TABLE public.collection_observations"
        " ADD COLUMN IF NOT EXISTS source_snapshot_id bigint"
    ]
    for statement in recorded:
        text_ = statement.strip()
        if text_.startswith("CREATE FUNCTION"):
            statements.append(
                text_.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)
            )
        elif text_.startswith("CREATE TRIGGER"):
            match = re.match(r"CREATE TRIGGER (\w+)\s+.*?ON (public\.\w+)", text_, re.S)
            assert match is not None
            statements.append(f"DROP TRIGGER IF EXISTS {match[1]} ON {match[2]}")
            statements.append(text_)
    assert statements
    return tuple(statements)


_DDL_STATEMENTS = _DDL_STATEMENTS + _hk8730_financial_data_ddl()


# Plain PostgreSQL equivalents of the production equity hypertables. Migration
# tests exercise the bridge separately against the pre-cutover table shape.
_DDL_STATEMENTS += tuple(
    f"""
    CREATE TABLE IF NOT EXISTS public.{market}_candles_1m (
        time timestamptz NOT NULL,
        symbol text NOT NULL,
        {venue} text NOT NULL,
        open numeric NOT NULL,
        high numeric NOT NULL,
        low numeric NOT NULL,
        close numeric NOT NULL,
        volume numeric NOT NULL,
        value numeric,
        {day} date,
        session_segment text,
        source text,
        retrieved_at timestamptz,
        batch_id text,
        receipt_ohlcv jsonb,
        UNIQUE (time, symbol, {venue})
    )
    """
    for market, venue, day in (
        ("kr", "venue", "session_date_kst"),
        ("us", "exchange", "session_date"),
    )
)


_DDL_STATEMENTS += tuple(
    f"""
    CREATE OR REPLACE VIEW public.{market}_candles_1m_evidence AS
        SELECT time, symbol, {venue}, {projection},
               {day}, session_segment, source, retrieved_at, batch_id
        FROM public.{market}_candles_1m
    """
    for market, venue, day in (
        ("kr", "venue", "session_date_kst"),
        ("us", "exchange", "session_date"),
    )
    for projection in (
        ", ".join(
            f"CASE WHEN receipt_ohlcv IS NULL THEN {column} "
            f"ELSE (receipt_ohlcv ->> {i})::numeric END AS {column}"
            for i, column in enumerate(
                ("open", "high", "low", "close", "volume", "value")
            )
        ),
    )
)
