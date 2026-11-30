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
        CREATE FUNCTION public.enforce_operator_watchlist_budget()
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
    # expand-contract: contract-step 7454
    op.execute("""
        CREATE TRIGGER enforce_market_budget BEFORE INSERT ON public.operator_watchlist_history
            FOR EACH ROW EXECUTE FUNCTION public.enforce_operator_watchlist_budget()
    """)
    # expand-contract: contract-step 7454
    op.execute("""
        CREATE FUNCTION public.enforce_strategy_promotion()
        RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog AS $$
        DECLARE
            backtest_ok boolean;
            mock_ok boolean;
            prior public.strategy_stage_events;
        BEGIN
            IF current_setting('transaction_isolation') <> 'read committed' THEN
                RAISE EXCEPTION 'strategy writes require READ COMMITTED';
            END IF;
            PERFORM pg_advisory_xact_lock(hashtextextended('strategy:' || NEW.strategy_id, 7454));

            SELECT * INTO prior FROM public.strategy_registry_current
                WHERE strategy_id = NEW.strategy_id;
            IF prior.version >= NEW.version THEN
                RAISE EXCEPTION 'concurrent strategy revision requires retry' USING ERRCODE = '40001';
            END IF;

            IF NEW.stage IN ('backtest_passed', 'live_candidate') THEN
                backtest_ok :=
                    (NEW.metrics->>'profit_factor_after_cost')::numeric >= 1.2
                    AND (NEW.metrics->>'profit_factor_after_cost')::numeric < 'Infinity'
                    AND (NEW.metrics->>'trades')::bigint >= 100
                    AND (NEW.metrics->>'backtest_bundles')::numeric > 0
                    AND (NEW.metrics->>'backtest_bundles')::bigint
                        <= (NEW.metrics->>'passed_backtest_bundles')::bigint * 2
                    AND (NEW.metrics->>'passed_backtest_bundles')::bigint
                        <= (NEW.metrics->>'backtest_bundles')::bigint;
                mock_ok := NEW.metrics->'mock_round_trip_succeeded' = 'true'::jsonb
                    AND (NEW.metrics->>'expectancy_after_cost')::numeric > 0
                    AND (NEW.metrics->>'expectancy_after_cost')::numeric < 'Infinity';
                IF NOT COALESCE(backtest_ok, false)
                    AND (NEW.stage = 'backtest_passed' OR NOT COALESCE(mock_ok, false)) THEN
                    RAISE EXCEPTION 'strategy promotion requires qualifying evidence';
                END IF;
            ELSIF NEW.stage = 'live' THEN
                IF prior.version IS NULL OR prior.stage NOT IN ('live_candidate', 'live')
                    OR prior.code_sha <> NEW.code_sha
                    OR NOT (prior.markets @> NEW.markets AND prior.markets <@ NEW.markets)
                    OR NEW.live_decision_ref IS NULL OR NEW.live_decision_ref NOT LIKE 'decision/%'
                    OR NOT COALESCE(NEW.live_decision_ref = ANY (NEW.evidence_refs), false) THEN
                    RAISE EXCEPTION 'live stage requires matching candidacy and an operator decision ref';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    # expand-contract: contract-step 7454
    op.execute("""
        CREATE TRIGGER enforce_promotion BEFORE INSERT ON public.strategy_stage_events
            FOR EACH ROW EXECUTE FUNCTION public.enforce_strategy_promotion()
    """)
    # expand-contract: contract-step 7454
    op.execute("""
        CREATE FUNCTION public.append_non_live_strategy_event(payload jsonb)
        RETURNS bigint LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
        DECLARE
            event public.strategy_stage_events;
            event_version bigint;
        BEGIN
            event := jsonb_populate_record(NULL::public.strategy_stage_events, payload);
            IF event.stage = 'live' THEN
                RAISE EXCEPTION 'live stage requires an operator writer';
            END IF;
            PERFORM pg_advisory_xact_lock(hashtextextended('strategy:' || event.strategy_id, 7454));
            IF EXISTS (
                SELECT FROM public.strategy_registry_current
                WHERE strategy_id = event.strategy_id AND stage = 'live'
            ) THEN
                RAISE EXCEPTION 'changing a live strategy requires an operator writer';
            END IF;
            INSERT INTO public.strategy_stage_events
                (strategy_id, code_sha, markets, price_inputs, non_price_inputs, stage,
                 evidence_refs, metrics, live_decision_ref)
            VALUES (event.strategy_id, event.code_sha, event.markets, event.price_inputs,
                    event.non_price_inputs, event.stage, event.evidence_refs, event.metrics,
                    event.live_decision_ref)
            RETURNING version INTO event_version;
            RETURN event_version;
        END;
        $$
    """)
    # expand-contract: contract-step 7454
    op.execute("""
        REVOKE ALL ON FUNCTION public.append_non_live_strategy_event(jsonb) FROM PUBLIC
    """)
    # expand-contract: contract-step 7454
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_app') THEN
                REVOKE INSERT ON public.operator_watchlist_history, public.strategy_stage_events
                    FROM at_app;
                GRANT EXECUTE ON FUNCTION public.append_non_live_strategy_event(jsonb) TO at_app;
                GRANT SELECT ON public.operator_watchlist_history,
                    public.operator_watchlist_current, public.strategy_registry_current TO at_app;
            END IF;
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_desk_login') THEN
                GRANT SELECT, INSERT ON public.operator_watchlist_history,
                    public.strategy_stage_events TO at_desk_login;
                GRANT SELECT ON public.operator_watchlist_current,
                    public.strategy_registry_current TO at_desk_login;
                GRANT USAGE ON SEQUENCE public.operator_watchlist_history_version_seq,
                    public.strategy_stage_events_version_seq TO at_desk_login;
                GRANT EXECUTE ON FUNCTION public.append_non_live_strategy_event(jsonb) TO at_desk_login;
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
    op.execute("DROP FUNCTION public.append_non_live_strategy_event(jsonb)")
    op.execute(
        "DROP VIEW public.strategy_registry_current, public.operator_watchlist_current"
    )
    op.execute(
        "DROP TABLE public.strategy_stage_events, public.operator_watchlist_history"
    )
    op.execute("DROP FUNCTION public.reject_strategy_registry_history_mutation()")
    op.execute("DROP FUNCTION public.enforce_strategy_promotion()")
    op.execute("DROP FUNCTION public.enforce_operator_watchlist_budget()")
