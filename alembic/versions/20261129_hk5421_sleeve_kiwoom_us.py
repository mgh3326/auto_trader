"""hk 5421: several strategy sleeves share one Kiwoom mock account.

Two additive changes:

1. The ``review.strategy_sleeves.account_mode/market`` CHECK gains one
   combination, ``kiwoom_mock_us`` / ``equity_us`` (mock only), so sleeves can
   share the US mock account the way they share the KR one (hk 5637). Every
   combination the previous CHECK accepted is still accepted and no live
   combination changes. The Python twin is
   ``app.models.strategy_sleeves.SLEEVE_ACCOUNT_MARKETS``; this migration carries
   its own literal copy and a test pins the two to each other.
2. A new append-only table ``review.kiwoom_mock_sleeve_sends``: one row per
   sleeve order sent on a shared Kiwoom mock account, written under the account
   lock after the send reservation and before the broker POST. The next order on
   the account counts it, also while the approval transaction that sent it has
   not committed its rung state. No foreign keys (the approval transaction may
   hold the rung row). UPDATE, DELETE and TRUNCATE are refused for every role;
   ``at_app`` gets SELECT and INSERT only, conditionally (hard rule 18).

Downgrade refuses while any ``kiwoom_mock_us`` sleeve or any sleeve-send row
exists (deleting them is not allowed), then restores the previous CHECK and
drops the empty table.

Revision ID: 20261129_hk5421_sleeve_kiwoom_us
Revises: 20261129_hk7347_krx_short_bal
Create Date: 2026-11-29
"""

# expand-contract: contract-step 5421
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261129_hk5421_sleeve_kiwoom_us"
down_revision: str | Sequence[str] | None = "20261129_hk7347_krx_short_bal"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CONSTRAINT = "ck_strategy_sleeves_account_market"
SENDS = "kiwoom_mock_sleeve_sends"
SENDS_FUNCTION = "kiwoom_mock_sleeve_sends_reject_mutation"

#: The CHECK 20261120_hk5637_sleeve_kiwoom installed, verbatim.
_PREVIOUS_ACCOUNT_MARKET_SQL = (
    "(account_mode = 'kis_live' AND market = 'equity_kr') OR "
    "(account_mode = 'kis_live' AND market = 'equity_us') OR "
    "(account_mode = 'toss_live' AND market = 'equity_kr') OR "
    "(account_mode = 'toss_live' AND market = 'equity_us') OR "
    "(account_mode = 'upbit' AND market = 'crypto') OR "
    "(account_mode = 'kiwoom_mock' AND market = 'equity_kr')"
)
ACCOUNT_MARKET_SQL = (
    _PREVIOUS_ACCOUNT_MARKET_SQL
    + " OR (account_mode = 'kiwoom_mock_us' AND market = 'equity_us')"
)

#: One statement per entry; idempotent. The test schema bootstrap installs
#: these too, so the DB tests exercise this exact DDL.
CHECK_DDL: tuple[str, ...] = (
    f"ALTER TABLE review.strategy_sleeves DROP CONSTRAINT IF EXISTS {CONSTRAINT}",
    f"ALTER TABLE review.strategy_sleeves ADD CONSTRAINT {CONSTRAINT} "
    f"CHECK ({ACCOUNT_MARKET_SQL})",
)

#: Idempotent insert-only guards for the send table (bootstrap reads this too).
GUARD_DDL: tuple[str, ...] = (
    f"""CREATE OR REPLACE FUNCTION review.{SENDS_FUNCTION}()
    RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        RAISE EXCEPTION '% is insert-only', TG_TABLE_NAME
            USING ERRCODE = 'restrict_violation';
    END
    $$""",
    f"DROP TRIGGER IF EXISTS trg_{SENDS}_insert_only ON review.{SENDS}",
    f"CREATE TRIGGER trg_{SENDS}_insert_only BEFORE UPDATE OR DELETE "
    f"ON review.{SENDS} FOR EACH ROW EXECUTE FUNCTION review.{SENDS_FUNCTION}()",
    f"DROP TRIGGER IF EXISTS trg_{SENDS}_no_truncate ON review.{SENDS}",
    f"CREATE TRIGGER trg_{SENDS}_no_truncate BEFORE TRUNCATE "
    f"ON review.{SENDS} FOR EACH STATEMENT "
    f"EXECUTE FUNCTION review.{SENDS_FUNCTION}()",
)

DOWNGRADE_GUARD = f"""
    DO $$
    BEGIN
        LOCK TABLE review.strategy_sleeves IN ACCESS EXCLUSIVE MODE;
        LOCK TABLE review.{SENDS} IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (
            SELECT 1 FROM review.strategy_sleeves
            WHERE account_mode = 'kiwoom_mock_us'
        ) THEN
            RAISE EXCEPTION 'kiwoom_mock_us sleeves exist; export them before downgrading'
                USING ERRCODE = 'restrict_violation';
        END IF;
        IF EXISTS (SELECT 1 FROM review.{SENDS}) THEN
            RAISE EXCEPTION '{SENDS} has rows; export them before downgrading'
                USING ERRCODE = 'restrict_violation';
        END IF;
    END;
    $$
"""


def upgrade() -> None:
    for statement in CHECK_DDL:
        op.execute(statement)
    op.create_table(
        SENDS,
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("account_mode", sa.Text(), nullable=False),
        sa.Column("sleeve_id", sa.BigInteger(), nullable=False),
        sa.Column("rung_id", sa.BigInteger(), nullable=False),
        sa.Column("client_order_id", sa.Text(), nullable=False),
        sa.Column("symbol", sa.Text(), nullable=False),
        sa.Column("side", sa.Text(), nullable=False),
        sa.Column("quantity", sa.Numeric(20, 8), nullable=False),
        sa.Column("price", sa.Numeric(20, 8), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint(
            "client_order_id", name="uq_kiwoom_mock_sleeve_sends_client_order_id"
        ),
        sa.CheckConstraint(
            "account_mode IN ('kiwoom_mock','kiwoom_mock_us')",
            name=op.f("ck_kiwoom_mock_sleeve_sends_account_mode"),
        ),
        sa.CheckConstraint(
            "side IN ('buy','sell')", name=op.f("ck_kiwoom_mock_sleeve_sends_side")
        ),
        sa.CheckConstraint(
            "quantity > 0", name=op.f("ck_kiwoom_mock_sleeve_sends_quantity_positive")
        ),
        sa.CheckConstraint(
            "price IS NULL OR price > 0",
            name=op.f("ck_kiwoom_mock_sleeve_sends_price_positive"),
        ),
        sa.CheckConstraint(
            "char_length(btrim(client_order_id)) BETWEEN 1 AND 128",
            name=op.f("ck_kiwoom_mock_sleeve_sends_client_order_id_nonblank"),
        ),
        schema="review",
    )
    op.create_index(
        "ix_kiwoom_mock_sleeve_sends_sleeve_id",
        SENDS,
        ["sleeve_id"],
        schema="review",
    )
    for statement in GUARD_DDL:
        op.execute(statement)
    # The Stage 4 role may not exist in dev and CI databases.
    op.execute(
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') "
        "THEN GRANT USAGE ON SCHEMA review TO at_app; "
        "GRANT SELECT, INSERT ON review.strategy_sleeves TO at_app; "
        f"GRANT SELECT, INSERT ON review.{SENDS} TO at_app; "
        f"GRANT USAGE, SELECT ON SEQUENCE review.{SENDS}_id_seq TO at_app; "
        "END IF; END $$"
    )


def downgrade() -> None:
    op.execute(DOWNGRADE_GUARD)
    op.execute(f"DROP TRIGGER IF EXISTS trg_{SENDS}_no_truncate ON review.{SENDS}")
    op.execute(f"DROP TRIGGER IF EXISTS trg_{SENDS}_insert_only ON review.{SENDS}")
    op.drop_index(
        "ix_kiwoom_mock_sleeve_sends_sleeve_id", table_name=SENDS, schema="review"
    )
    op.drop_table(SENDS, schema="review")
    op.execute(f"DROP FUNCTION IF EXISTS review.{SENDS_FUNCTION}()")
    op.execute(f"ALTER TABLE review.strategy_sleeves DROP CONSTRAINT {CONSTRAINT}")
    op.execute(
        f"ALTER TABLE review.strategy_sleeves ADD CONSTRAINT {CONSTRAINT} "
        f"CHECK ({_PREVIOUS_ACCOUNT_MARKET_SQL})"
    )
