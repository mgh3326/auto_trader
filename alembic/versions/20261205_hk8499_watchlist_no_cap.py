"""Drop the watchlist market total budget cap (hk 8499).

Operator decision decision/2026-12-05/at-upbit-accumulate-by-strategy item 1:
the 3,000,000 KRW market total is removed. The per-symbol budget stays
positive. The advisory lock and the READ COMMITTED and concurrent-revision
guards in the trigger stay unchanged.
"""

from alembic import op

revision = "20261205_hk8499_watchlist_no_cap"
down_revision = "20261205_hk8497_accumulation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # expand-contract: contract-step 8499
    op.execute("""
        ALTER TABLE public.operator_watchlist_history
            DROP CONSTRAINT operator_watchlist_history_budget_krw_check,
            ADD CONSTRAINT operator_watchlist_history_budget_krw_check
                CHECK (budget_krw > 0 AND budget_krw < 'Infinity')
    """)
    # expand-contract: contract-step 8499
    op.execute("""
        CREATE OR REPLACE FUNCTION public.enforce_operator_watchlist_budget()
        RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog AS $$
        BEGIN
            IF current_setting('transaction_isolation') <> 'read committed' THEN
                RAISE EXCEPTION 'watchlist writes require READ COMMITTED';
            END IF;
            PERFORM pg_advisory_xact_lock(hashtextextended('watchlist:' || NEW.market, 7454));
            IF EXISTS (
                SELECT FROM public.operator_watchlist_history
                WHERE market = NEW.market AND symbol = NEW.symbol AND version >= NEW.version
            ) THEN
                RAISE EXCEPTION 'concurrent watchlist revision requires retry' USING ERRCODE = '40001';
            END IF;
            RETURN NEW;
        END;
        $$
    """)


def downgrade() -> None:
    # Lock out writers before validating, and keep the lock through the DDL below,
    # so no revision can change the result between the check and the restore.
    op.execute("LOCK TABLE public.operator_watchlist_history IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT FROM public.operator_watchlist_history WHERE budget_krw > 3000000
            ) THEN
                RAISE EXCEPTION 'cannot restore the 3000000 KRW per-symbol bound: a history row exceeds it';
            END IF;
            IF EXISTS (
                SELECT FROM public.operator_watchlist_current
                GROUP BY market HAVING SUM(budget_krw) > 3000000
            ) THEN
                RAISE EXCEPTION 'cannot restore the 3000000 KRW market total: an active market exceeds it';
            END IF;
        END $$
    """)
    op.execute("""
        ALTER TABLE public.operator_watchlist_history
            DROP CONSTRAINT operator_watchlist_history_budget_krw_check,
            ADD CONSTRAINT operator_watchlist_history_budget_krw_check
                CHECK (budget_krw > 0 AND budget_krw <= 3000000)
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION public.enforce_operator_watchlist_budget()
        RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog AS $$
        BEGIN
            IF current_setting('transaction_isolation') <> 'read committed' THEN
                RAISE EXCEPTION 'watchlist writes require READ COMMITTED';
            END IF;
            PERFORM pg_advisory_xact_lock(hashtextextended('watchlist:' || NEW.market, 7454));
            IF EXISTS (
                SELECT FROM public.operator_watchlist_history
                WHERE market = NEW.market AND symbol = NEW.symbol AND version >= NEW.version
            ) THEN
                RAISE EXCEPTION 'concurrent watchlist revision requires retry' USING ERRCODE = '40001';
            END IF;
            IF NOT NEW.removed AND NEW.budget_krw + (
                SELECT COALESCE(SUM(budget_krw), 0)
                FROM public.operator_watchlist_current
                WHERE market = NEW.market AND symbol <> NEW.symbol
            ) > 3000000 THEN
                RAISE EXCEPTION 'market budget exceeds 3000000 KRW';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
