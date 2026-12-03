"""Add board strategy approvals and the promote/pause function (hk 8221).

Revision ID: 20261203_hk8221_approval
Revises: 20261203_hk8209_merge_heads
Create Date: 2026-12-03
"""

# expand-contract: contract-step 8221

from alembic import op

revision = "20261203_hk8221_approval"
down_revision = "20261203_hk8209_merge_heads"
branch_labels = None
depends_on = None

FUNCTION = "review.record_strategy_approval(text, text, text, text, text, text)"

# The live branch keeps the hk 7454 rule. An approval reference is checked in
# its own statement so that a writer citing `decision/…` needs no privilege on
# review.strategy_approvals (PostgreSQL checks a whole expression's tables).
LIVE_BRANCH_7454 = """
                IF prior.version IS NULL OR prior.stage NOT IN ('live_candidate', 'live')
                    OR prior.code_sha <> NEW.code_sha
                    OR NOT (prior.markets @> NEW.markets AND prior.markets <@ NEW.markets)
                    OR NEW.live_decision_ref IS NULL OR NEW.live_decision_ref NOT LIKE 'decision/%'
                    OR NOT COALESCE(NEW.live_decision_ref = ANY (NEW.evidence_refs), false) THEN
                    RAISE EXCEPTION 'live stage requires matching candidacy and an operator decision ref';
                END IF;
"""
LIVE_BRANCH_8221 = """
                IF prior.version IS NULL OR prior.stage NOT IN ('live_candidate', 'live')
                    OR prior.code_sha <> NEW.code_sha
                    OR NOT (prior.markets @> NEW.markets AND prior.markets <@ NEW.markets)
                    OR NEW.live_decision_ref IS NULL
                    OR NOT (NEW.live_decision_ref LIKE 'decision/%'
                            OR NEW.live_decision_ref LIKE 'strategy-approval:%')
                    OR NOT COALESCE(NEW.live_decision_ref = ANY (NEW.evidence_refs), false) THEN
                    RAISE EXCEPTION 'live stage requires matching candidacy and an operator decision ref';
                END IF;
                IF NEW.live_decision_ref LIKE 'strategy-approval:%' THEN
                    IF NOT EXISTS (
                        SELECT FROM review.strategy_approvals a
                        WHERE 'strategy-approval:' || a.id::text = NEW.live_decision_ref
                          AND a.action = 'approve' AND a.strategy_id = NEW.strategy_id
                          AND a.code_sha = NEW.code_sha AND ARRAY[a.market] = NEW.markets
                    ) THEN
                        RAISE EXCEPTION 'live stage cites no matching strategy approval';
                    END IF;
                END IF;
            ELSIF NEW.stage = 'paused' THEN
                IF prior.version IS NULL OR prior.stage <> 'live'
                    OR prior.code_sha <> NEW.code_sha
                    OR NOT (prior.markets @> NEW.markets AND prior.markets <@ NEW.markets) THEN
                    RAISE EXCEPTION 'paused stage requires the matching live strategy';
                END IF;
"""


def _promotion_trigger_function(live_branch: str) -> str:
    return f"""
        CREATE OR REPLACE FUNCTION public.enforce_strategy_promotion()
        RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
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
            ELSIF NEW.stage = 'live' THEN{live_branch}            END IF;
            RETURN NEW;
        END;
        $$
    """


def _non_live_writer(refused: str) -> str:
    # CREATE OR REPLACE keeps the hk 7454 owner and EXECUTE grants.
    return f"""
        CREATE OR REPLACE FUNCTION public.append_non_live_strategy_event(payload jsonb)
        RETURNS bigint LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
        DECLARE
            event public.strategy_stage_events;
            event_version bigint;
        BEGIN
            event := jsonb_populate_record(NULL::public.strategy_stage_events, payload);
            IF event.stage IN ({refused}) THEN
                RAISE EXCEPTION USING MESSAGE = event.stage || ' stage requires an operator writer';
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
    """


def _stage_check(stages: str) -> str:
    return f"""
        ALTER TABLE public.strategy_stage_events
            DROP CONSTRAINT strategy_stage_events_stage_check,
            ADD CONSTRAINT strategy_stage_events_stage_check CHECK (stage IN ({stages}))
    """


def upgrade() -> None:
    op.execute("""
        CREATE TABLE review.strategy_approvals (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            request_id text NOT NULL UNIQUE CHECK (btrim(request_id) <> ''),
            strategy_id text NOT NULL CHECK (btrim(strategy_id) <> ''),
            code_sha text NOT NULL CHECK (code_sha ~ '^([0-9a-f]{40}|[0-9a-f]{64})$'),
            market text NOT NULL CHECK (market IN ('kr', 'upbit', 'binance', 'us_day')),
            action text NOT NULL CHECK (action IN ('approve', 'pause')),
            operator_email text NOT NULL CHECK (operator_email ~ '^[^[:space:]@]+@[^[:space:]@]+$'),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    op.execute("""
        CREATE TRIGGER reject_history_mutation
            BEFORE UPDATE OR DELETE OR TRUNCATE ON review.strategy_approvals
            FOR EACH STATEMENT EXECUTE FUNCTION public.reject_strategy_registry_history_mutation()
    """)
    op.execute(
        "ALTER TABLE review.strategy_approvals ENABLE ALWAYS TRIGGER reject_history_mutation"
    )
    op.execute(
        _stage_check(
            "'backtest_passed', 'mock_running', 'live_candidate', 'live', 'paused', 'retired'"
        )
    )
    op.execute(_promotion_trigger_function(LIVE_BRANCH_8221))
    op.execute(_non_live_writer("'live', 'paused'"))
    # Refusals return before any write. The lock order is request, then strategy.
    op.execute("""
        CREATE FUNCTION review.record_strategy_approval(
            p_request_id text, p_strategy_id text, p_action text,
            p_code_sha text, p_market text, p_operator_email text
        )
        RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
        DECLARE
            approval review.strategy_approvals;
            latest public.strategy_stage_events;
            next_stage text;
            ref text;
            event_version bigint;
        BEGIN
            IF current_setting('transaction_isolation') <> 'read committed' THEN
                RAISE EXCEPTION 'strategy approvals require READ COMMITTED';
            END IF;
            IF p_action IS NULL OR p_action NOT IN ('approve', 'pause') THEN
                RAISE EXCEPTION 'unknown strategy approval action';
            END IF;
            PERFORM pg_advisory_xact_lock(hashtextextended('strategy-approval:' || p_request_id, 8221));
            PERFORM pg_advisory_xact_lock(hashtextextended('strategy:' || p_strategy_id, 7454));

            SELECT * INTO approval FROM review.strategy_approvals WHERE request_id = p_request_id;
            IF FOUND THEN
                IF (approval.strategy_id, approval.action, approval.code_sha, approval.market,
                    approval.operator_email)
                    IS DISTINCT FROM
                   (p_strategy_id, p_action, p_code_sha, p_market, p_operator_email) THEN
                    RETURN jsonb_build_object('refused', 'request_id_conflict');
                END IF;
                SELECT version INTO event_version FROM public.strategy_stage_events
                    WHERE strategy_id = p_strategy_id
                      AND evidence_refs = ARRAY['strategy-approval:' || approval.id::text]
                    ORDER BY version LIMIT 1;
                RETURN jsonb_build_object(
                    'approval_id', approval.id, 'version', event_version,
                    'stage', CASE p_action WHEN 'approve' THEN 'live' ELSE 'paused' END,
                    'created_at', approval.created_at, 'replayed', true);
            END IF;

            SELECT * INTO latest FROM public.strategy_registry_current
                WHERE strategy_id = p_strategy_id;
            IF NOT FOUND THEN
                RETURN jsonb_build_object('refused', 'strategy_not_found');
            ELSIF p_action = 'approve' AND latest.stage <> 'live_candidate' THEN
                RETURN jsonb_build_object('refused', 'not_live_candidate');
            ELSIF p_action = 'pause' AND latest.stage <> 'live' THEN
                RETURN jsonb_build_object('refused', 'not_live');
            ELSIF latest.code_sha IS DISTINCT FROM p_code_sha THEN
                RETURN jsonb_build_object('refused', 'code_sha_mismatch');
            ELSIF (p_action = 'approve' AND latest.markets IS DISTINCT FROM ARRAY[p_market])
                OR NOT COALESCE(p_market = ANY (latest.markets), false) THEN
                RETURN jsonb_build_object('refused', 'market_mismatch');
            END IF;

            INSERT INTO review.strategy_approvals
                (request_id, strategy_id, code_sha, market, action, operator_email)
            VALUES (p_request_id, p_strategy_id, p_code_sha, p_market, p_action, p_operator_email)
            RETURNING * INTO approval;
            ref := 'strategy-approval:' || approval.id::text;
            next_stage := CASE p_action WHEN 'approve' THEN 'live' ELSE 'paused' END;
            INSERT INTO public.strategy_stage_events
                (strategy_id, code_sha, markets, price_inputs, non_price_inputs, stage,
                 evidence_refs, metrics, live_decision_ref)
            VALUES (latest.strategy_id, latest.code_sha, latest.markets, latest.price_inputs,
                    latest.non_price_inputs, next_stage, ARRAY[ref], latest.metrics,
                    CASE p_action WHEN 'approve' THEN ref END)
            RETURNING version INTO event_version;
            RETURN jsonb_build_object(
                'approval_id', approval.id, 'version', event_version, 'stage', next_stage,
                'created_at', approval.created_at, 'replayed', false);
        END;
        $$
    """)
    op.execute("REVOKE ALL ON TABLE review.strategy_approvals FROM PUBLIC")
    op.execute(f"REVOKE ALL ON FUNCTION {FUNCTION} FROM PUBLIC")
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_app') THEN
                REVOKE ALL ON TABLE review.strategy_approvals FROM at_app;
                REVOKE ALL ON FUNCTION {FUNCTION} FROM at_app;
                GRANT SELECT ON TABLE public.strategy_stage_events TO at_app;
            END IF;
        END;
        $$
    """)
    # Replayable. A runner that may not create the role or hand over the
    # function rolls this block back and at_app gets no EXECUTE (fail closed).
    # EXECUTE is granted before the ownership transfer, while we may grant it.
    op.execute(f"""
        DO $strategy_approver$
        BEGIN
            IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_strategy_approver') THEN
                CREATE ROLE at_strategy_approver NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB
                    NOCREATEROLE NOREPLICATION NOBYPASSRLS;
            END IF;
            IF EXISTS (
                SELECT FROM pg_roles WHERE rolname = 'at_strategy_approver'
                  AND (rolcanlogin OR rolinherit OR rolsuper OR rolcreatedb OR rolcreaterole
                       OR rolreplication OR rolbypassrls)
            ) OR EXISTS (
                SELECT FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member
                WHERE r.rolname = 'at_strategy_approver'
            ) THEN
                RAISE EXCEPTION 'at_strategy_approver must be an unprivileged NOLOGIN NOINHERIT role';
            END IF;
            GRANT USAGE ON SCHEMA public, review TO at_strategy_approver;
            GRANT SELECT ON TABLE public.strategy_registry_current TO at_strategy_approver;
            GRANT SELECT, INSERT ON TABLE public.strategy_stage_events,
                review.strategy_approvals TO at_strategy_approver;
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_app') THEN
                IF pg_has_role('at_app', 'at_strategy_approver', 'MEMBER') THEN
                    RAISE EXCEPTION 'at_app must not be a member of at_strategy_approver';
                END IF;
                GRANT EXECUTE ON FUNCTION {FUNCTION} TO at_app;
            END IF;
            GRANT CREATE ON SCHEMA review TO at_strategy_approver;
            ALTER FUNCTION {FUNCTION} OWNER TO at_strategy_approver;
            REVOKE CREATE ON SCHEMA review FROM at_strategy_approver;
        EXCEPTION WHEN insufficient_privilege THEN
            -- No format placeholder: offline rendering doubles percent signs.
            RAISE WARNING 'Strategy approval grants skipped' USING DETAIL = SQLERRM;
        END;
        $strategy_approver$
    """)


def downgrade() -> None:
    op.execute("""
        LOCK TABLE review.strategy_approvals, public.strategy_stage_events
            IN ACCESS EXCLUSIVE MODE
    """)
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM review.strategy_approvals)
                OR EXISTS (SELECT FROM public.strategy_stage_events WHERE stage = 'paused') THEN
                RAISE EXCEPTION 'refusing to drop recorded strategy approvals'
                    USING ERRCODE = 'restrict_violation';
            END IF;
        END;
        $$
    """)
    op.execute(f"DROP FUNCTION {FUNCTION}")
    op.execute(_non_live_writer("'live'"))
    op.execute(_promotion_trigger_function(LIVE_BRANCH_7454))
    op.execute(
        _stage_check(
            "'backtest_passed', 'mock_running', 'live_candidate', 'live', 'retired'"
        )
    )
    op.execute("DROP TABLE review.strategy_approvals")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_strategy_approver') THEN
                REVOKE ALL ON TABLE public.strategy_registry_current,
                    public.strategy_stage_events FROM at_strategy_approver;
                REVOKE ALL ON SCHEMA public, review FROM at_strategy_approver;
            END IF;
        END;
        $$
    """)
