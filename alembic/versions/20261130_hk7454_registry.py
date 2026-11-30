"""Add operator watchlist revisions and strategy stage events (hk 7454)."""

# expand-contract: expand-step 7454

from alembic import op

revision = "20261130_hk7454_registry"
down_revision = "20261129_hk7372_upbit_pilot"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # expand-contract: contract-step 7454
    op.execute("""
        CREATE TABLE public.operator_watchlist_history (
            version bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            market text NOT NULL CHECK (market = ANY (ARRAY['kr','upbit','binance','us_day']::text[])),
            symbol text NOT NULL CHECK (symbol ~ '^[A-Z0-9]+([.-][A-Z0-9]+)*$'),
            budget_krw numeric NOT NULL CHECK (budget_krw > 0 AND budget_krw <= 3000000),
            allowed_side text NOT NULL CHECK (allowed_side IN ('buy', 'sell', 'both')),
            max_buy_price numeric CHECK (max_buy_price > 0 AND max_buy_price < 'Infinity'),
            min_sell_price numeric CHECK (min_sell_price > 0 AND min_sell_price < 'Infinity'),
            removed boolean NOT NULL DEFAULT false,
            actor text NOT NULL CHECK (actor ~ '^operator:[^[:space:]:]+$'),
            reason text NOT NULL CHECK (btrim(reason) <> ''),
            recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    # expand-contract: contract-step 7454
    op.execute("""
        CREATE INDEX operator_watchlist_history_lookup
            ON public.operator_watchlist_history (market, symbol, version DESC)
    """)
    # expand-contract: contract-step 7454
    op.execute("""
        CREATE VIEW public.operator_watchlist_current AS
        SELECT * FROM (
            SELECT DISTINCT ON (market, symbol) *
            FROM public.operator_watchlist_history
            ORDER BY market, symbol, version DESC
        ) AS latest WHERE NOT removed
    """)
    # expand-contract: contract-step 7454
    op.execute("""
        CREATE TABLE public.strategy_stage_events (
            version bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            strategy_id text NOT NULL CHECK (btrim(strategy_id) <> ''),
            code_sha text NOT NULL CHECK (code_sha ~ '^([0-9a-f]{40}|[0-9a-f]{64})$'),
            markets text[] NOT NULL CHECK (
                cardinality(markets) > 0 AND markets <@ ARRAY['kr','upbit','binance','us_day']::text[]
            ),
            price_inputs text[] NOT NULL,
            non_price_inputs text[] NOT NULL,
            stage text NOT NULL CHECK (stage IN (
                'backtest_passed', 'mock_running', 'live_candidate', 'live', 'retired'
            )),
            evidence_refs text[] NOT NULL CHECK (cardinality(evidence_refs) > 0),
            metrics jsonb NOT NULL CHECK (jsonb_typeof(metrics) = 'object'),
            live_decision_ref text,
            recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    # expand-contract: contract-step 7454
    op.execute("""
        CREATE INDEX strategy_stage_events_lookup
            ON public.strategy_stage_events (strategy_id, version DESC)
    """)
    # expand-contract: contract-step 7454
    op.execute("""
        CREATE VIEW public.strategy_registry_current AS
        SELECT DISTINCT ON (strategy_id) *
        FROM public.strategy_stage_events ORDER BY strategy_id, version DESC
    """)
    # expand-contract: contract-step 7454
    op.execute("""
        CREATE FUNCTION public.reject_strategy_registry_history_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'strategy stack history is append-only';
        END;
        $$
    """)
    # expand-contract: contract-step 7454
    op.execute("""
        CREATE TRIGGER reject_history_mutation
            BEFORE UPDATE OR DELETE OR TRUNCATE ON public.operator_watchlist_history
            FOR EACH STATEMENT EXECUTE FUNCTION public.reject_strategy_registry_history_mutation()
    """)
    # expand-contract: contract-step 7454
    op.execute("""
        CREATE TRIGGER reject_history_mutation
            BEFORE UPDATE OR DELETE OR TRUNCATE ON public.strategy_stage_events
            FOR EACH STATEMENT EXECUTE FUNCTION public.reject_strategy_registry_history_mutation()
    """)
    # expand-contract: contract-step 7454
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_app') THEN
                REVOKE INSERT ON public.operator_watchlist_history FROM at_app;
                GRANT SELECT, INSERT ON public.strategy_stage_events TO at_app;
                GRANT USAGE ON SEQUENCE public.strategy_stage_events_version_seq TO at_app;
                GRANT SELECT ON public.operator_watchlist_history,
                    public.operator_watchlist_current, public.strategy_registry_current TO at_app;
            END IF;
        END;
        $$
    """)


def downgrade() -> None:
    op.execute("""
        LOCK TABLE public.strategy_stage_events, public.operator_watchlist_history
            IN ACCESS EXCLUSIVE MODE
    """)
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM public.operator_watchlist_history)
                OR EXISTS (SELECT FROM public.strategy_stage_events) THEN
                RAISE EXCEPTION 'refusing to drop recorded strategy stack history'
                    USING ERRCODE = 'restrict_violation';
            END IF;
        END;
        $$
    """)
    op.execute(
        "DROP VIEW public.strategy_registry_current, public.operator_watchlist_current"
    )
    op.execute(
        "DROP TABLE public.strategy_stage_events, public.operator_watchlist_history"
    )
    op.execute("DROP FUNCTION public.reject_strategy_registry_history_mutation()")
