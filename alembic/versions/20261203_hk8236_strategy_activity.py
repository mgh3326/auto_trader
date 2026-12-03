"""Add regular US market to the strategy registry vocabulary (hk 8236)."""

# expand-contract: expand-step 8236

from alembic import op

revision = "20261203_hk8236_activity"
down_revision = "20261203_hk8235_long_theses"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # expand-contract: contract-step 8236
    op.execute("""
        ALTER TABLE public.operator_watchlist_history
            DROP CONSTRAINT operator_watchlist_history_market_check,
            ADD CONSTRAINT operator_watchlist_history_market_check
                CHECK (market = ANY (ARRAY['kr','us','upbit','binance','us_day']::text[]))
    """)
    # expand-contract: contract-step 8236
    op.execute("""
        ALTER TABLE public.strategy_stage_events
            DROP CONSTRAINT strategy_stage_events_markets_check,
            ADD CONSTRAINT strategy_stage_events_markets_check
                CHECK (cardinality(markets) > 0 AND
                       markets <@ ARRAY['kr','us','upbit','binance','us_day']::text[])
    """)
    # expand-contract: contract-step 8236
    op.execute("""
        ALTER TABLE review.strategy_approvals
            DROP CONSTRAINT strategy_approvals_market_check,
            ADD CONSTRAINT strategy_approvals_market_check
                CHECK (market IN ('kr', 'us', 'upbit', 'binance', 'us_day'))
    """)


def downgrade() -> None:
    # expand-contract: contract-step 8236
    op.execute("""
        DO $$
        BEGIN
            LOCK TABLE public.operator_watchlist_history,
                       public.strategy_stage_events,
                       review.strategy_approvals IN ACCESS EXCLUSIVE MODE;
            IF EXISTS (SELECT FROM public.operator_watchlist_history WHERE market = 'us')
               OR EXISTS (SELECT FROM public.strategy_stage_events WHERE 'us' = ANY(markets))
               OR EXISTS (SELECT FROM review.strategy_approvals WHERE market = 'us') THEN
                RAISE EXCEPTION 'strategy registry contains us market rows; export before downgrading'
                    USING ERRCODE = 'restrict_violation';
            END IF;
        END;
        $$
    """)
    # expand-contract: contract-step 8236
    op.execute("""
        ALTER TABLE public.operator_watchlist_history
            DROP CONSTRAINT operator_watchlist_history_market_check,
            ADD CONSTRAINT operator_watchlist_history_market_check
                CHECK (market = ANY (ARRAY['kr','upbit','binance','us_day']::text[]))
    """)
    # expand-contract: contract-step 8236
    op.execute("""
        ALTER TABLE public.strategy_stage_events
            DROP CONSTRAINT strategy_stage_events_markets_check,
            ADD CONSTRAINT strategy_stage_events_markets_check
                CHECK (cardinality(markets) > 0 AND
                       markets <@ ARRAY['kr','upbit','binance','us_day']::text[])
    """)
    op.execute("""
        ALTER TABLE review.strategy_approvals
            DROP CONSTRAINT strategy_approvals_market_check,
            ADD CONSTRAINT strategy_approvals_market_check
                CHECK (market IN ('kr', 'upbit', 'binance', 'us_day'))
    """)
