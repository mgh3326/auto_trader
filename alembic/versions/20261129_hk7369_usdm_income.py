"""hk 7369: append-only review.binance_usdm_income.

Additive. One new table for Binance USD-M Futures Demo income evidence
(``GET /fapi/v1/income``: FUNDING_FEE / COMMISSION / REALIZED_PNL), keeping
the provider ``tranId``, ``time`` and exact decimal ``income``. ``tranId``
is unique per ``incomeType`` at the provider, so the dedupe key is the
``(income_type, tran_id)`` pair. UPDATE, DELETE and TRUNCATE are rejected by
triggers for every role. ``at_app`` receives SELECT and INSERT on the table
and its id sequence only when the role exists (hard rule 18). ``downgrade``
refuses while any row exists.
"""

# expand-contract: contract-step 7369

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261129_hk7369_usdm_income"
# origin/main forked at hk7314: hk7326_dbsec_md and hk7360_us_pfwd are sibling
# heads. Depending on both keeps this revision the single head until main
# consolidates the fork; the tuple resolves either way it is repaired.
down_revision: str | Sequence[str] | None = (
    "20261129_hk7326_dbsec_md",
    "20261129_hk7360_us_pfwd",
)
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = "review"
TABLE = "binance_usdm_income"
TRIGGER_FUNCTION = "binance_usdm_income_reject_mutation"

INCOME_TYPES = ("FUNDING_FEE", "COMMISSION", "REALIZED_PNL")
ATTRIBUTIONS = ("matched", "no_symbol", "no_window")


def _in_list(values: tuple[str, ...]) -> str:
    return ",".join(f"'{value}'" for value in values)


# Idempotent guard DDL. The test schema bootstrap reads this tuple (one source).
GUARD_DDL: tuple[str, ...] = (
    f"""CREATE OR REPLACE FUNCTION {SCHEMA}.{TRIGGER_FUNCTION}()
    RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        RAISE EXCEPTION '% is append-only', TG_TABLE_NAME
            USING ERRCODE = 'restrict_violation';
    END
    $$""",
    f"DROP TRIGGER IF EXISTS trg_{TABLE}_append_only ON {SCHEMA}.{TABLE}",
    f"CREATE TRIGGER trg_{TABLE}_append_only "
    f"BEFORE UPDATE OR DELETE ON {SCHEMA}.{TABLE} "
    f"FOR EACH ROW EXECUTE FUNCTION {SCHEMA}.{TRIGGER_FUNCTION}()",
    f"DROP TRIGGER IF EXISTS trg_{TABLE}_no_truncate ON {SCHEMA}.{TABLE}",
    f"CREATE TRIGGER trg_{TABLE}_no_truncate BEFORE TRUNCATE ON {SCHEMA}.{TABLE} "
    f"FOR EACH STATEMENT EXECUTE FUNCTION {SCHEMA}.{TRIGGER_FUNCTION}()",
)
# Stage-4 role may not exist in development or CI databases.
GRANT_DDL: tuple[str, ...] = (
    f"""DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
    GRANT USAGE ON SCHEMA {SCHEMA} TO at_app;
    GRANT SELECT, INSERT ON {SCHEMA}.{TABLE} TO at_app;
    GRANT USAGE, SELECT ON SEQUENCE {SCHEMA}.{TABLE}_id_seq TO at_app;
    END IF; END $$""",
)


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.BigInteger(), primary_key=True, nullable=False),
        sa.Column("tran_id", sa.Text(), nullable=False),
        sa.Column("income_type", sa.Text(), nullable=False),
        sa.Column("symbol", sa.Text(), nullable=True),
        sa.Column("income", sa.Numeric(38, 18), nullable=False),
        sa.Column("asset", sa.Text(), nullable=False),
        sa.Column("income_time", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("trade_id", sa.Text(), nullable=True),
        sa.Column("info", sa.Text(), nullable=True),
        sa.Column("signal_key", sa.Text(), nullable=True),
        sa.Column("attribution", sa.Text(), nullable=False),
        sa.Column("first_received_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("clock_timestamp()"),
        ),
        sa.UniqueConstraint(
            "income_type", "tran_id", name="uq_binance_usdm_income_type_tran"
        ),
        sa.CheckConstraint(
            f"income_type IN ({_in_list(INCOME_TYPES)})",
            name="ck_binance_usdm_income_type",
        ),
        sa.CheckConstraint(
            f"attribution IN ({_in_list(ATTRIBUTIONS)})",
            name="ck_binance_usdm_income_attribution",
        ),
        sa.CheckConstraint(
            "btrim(tran_id) <> '' AND btrim(asset) <> ''",
            name="ck_binance_usdm_income_nonblank",
        ),
        schema=SCHEMA,
    )
    op.create_index(
        "ix_binance_usdm_income_signal", TABLE, ["signal_key"], schema=SCHEMA
    )
    op.create_index(
        "ix_binance_usdm_income_time", TABLE, ["income_time"], schema=SCHEMA
    )
    # expand-contract: contract-step 7369
    for statement in GUARD_DDL:
        op.execute(statement)
    # expand-contract: contract-step 7369
    for statement in GRANT_DDL:
        op.execute(statement)


def downgrade() -> None:
    # The ACCESS EXCLUSIVE lock is held to transaction end, so the EXISTS
    # check below cannot race a concurrent insert.
    op.execute(f"LOCK TABLE {SCHEMA}.{TABLE} IN ACCESS EXCLUSIVE MODE")
    op.execute(
        f"""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM {SCHEMA}.{TABLE}) THEN
            RAISE EXCEPTION 'refusing to downgrade: {TABLE} contains records'
                USING ERRCODE = 'restrict_violation';
        END IF;
        END $$"""
    )
    # expand-contract: contract-step 7369
    op.execute(f"DROP TRIGGER IF EXISTS trg_{TABLE}_no_truncate ON {SCHEMA}.{TABLE}")
    # expand-contract: contract-step 7369
    op.execute(f"DROP TRIGGER IF EXISTS trg_{TABLE}_append_only ON {SCHEMA}.{TABLE}")
    op.drop_table(TABLE, schema=SCHEMA)
    # expand-contract: contract-step 7369
    op.execute(f"DROP FUNCTION IF EXISTS {SCHEMA}.{TRIGGER_FUNCTION}()")
