"""Store append-only operator long-horizon theses (hk 8235)."""

from alembic import op

revision = "20261203_hk8235_long_theses"
down_revision = "20261203_hk8221_approval"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # expand-contract: contract-step 8235
    op.execute("""
        CREATE TABLE review.long_horizon_theses (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            account_ref text NOT NULL CHECK (
                length(account_ref) <= 128 AND
                account_ref ~ '^([a-z][a-z0-9_-]*:[0-9a-f]{16}|acct_[0-9a-f]{32})$'
            ),
            market text NOT NULL CHECK (market IN ('kr','kr_nxt','us','us_day','upbit')),
            symbol text NOT NULL CHECK (
                CASE
                    WHEN market IN ('kr','kr_nxt') THEN symbol ~ '^[0-9A-Z]{6}$'
                    WHEN market IN ('us','us_day') THEN
                        symbol ~ '^[A-Z][A-Z0-9]{0,9}([.][A-Z0-9]{1,4})?$'
                    ELSE symbol ~ '^KRW-[A-Z0-9]{1,20}$'
                END
            ),
            thesis text NOT NULL CHECK (thesis ~ '[^[:space:]]'),
            invalidate_at_or_below numeric,
            invalidate_at_or_above numeric,
            non_price_invalidation text CHECK (non_price_invalidation ~ '[^[:space:]]'),
            non_price_invalidated boolean NOT NULL,
            next_review_date date NOT NULL,
            recorded_by text NOT NULL CHECK (
                length(recorded_by) <= 128 AND recorded_by ~ '^operator:[^[:space:]]+$'
            ),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            CHECK (invalidate_at_or_below > 0 AND invalidate_at_or_below < 'Infinity'),
            CHECK (invalidate_at_or_above > 0 AND invalidate_at_or_above < 'Infinity'),
            CHECK (invalidate_at_or_below < invalidate_at_or_above),
            CHECK (NOT non_price_invalidated OR non_price_invalidation IS NOT NULL),
            CHECK (num_nonnulls(invalidate_at_or_below, invalidate_at_or_above,
                                non_price_invalidation) > 0)
        );
    """)
    # expand-contract: contract-step 8235
    op.execute("""
        CREATE INDEX ix_long_horizon_theses_latest ON review.long_horizon_theses
            (account_ref, market, symbol, created_at DESC, id DESC);
    """)
    # expand-contract: contract-step 8235
    op.execute("""
        CREATE FUNCTION review.refuse_long_horizon_thesis_mutation()
        RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            RAISE EXCEPTION 'long_horizon_theses is append-only';
        END;
        $$;
    """)
    # expand-contract: contract-step 8235
    op.execute("""
        CREATE TRIGGER long_horizon_theses_append_only
            BEFORE UPDATE OR DELETE OR TRUNCATE ON review.long_horizon_theses
            FOR EACH STATEMENT EXECUTE FUNCTION review.refuse_long_horizon_thesis_mutation();
    """)
    # expand-contract: contract-step 8235
    op.execute("""
        DO $$
        BEGIN
            REVOKE ALL ON review.long_horizon_theses FROM PUBLIC;
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_app') THEN
                REVOKE ALL ON review.long_horizon_theses FROM at_app;
                GRANT SELECT ON review.long_horizon_theses TO at_app;
            END IF;
        END;
        $$;
    """)
    # Replayable by the object owner after Stage 3 provisions at_desk_login.
    # expand-contract: contract-step 8235
    op.execute("""
        DO $thesis_operator$
        BEGIN
            IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_desk_login') THEN
                RAISE WARNING 'Long-horizon thesis grants skipped: at_desk_login is absent';
                RETURN;
            END IF;
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_app') THEN
                IF pg_has_role('at_app', 'at_desk_login', 'MEMBER') THEN
                    RAISE EXCEPTION 'at_app must not be a member of at_desk_login';
                END IF;
            END IF;
            GRANT USAGE ON SCHEMA review TO at_desk_login;
            GRANT SELECT ON review.long_horizon_theses TO at_desk_login;
            GRANT INSERT (account_ref, market, symbol, thesis, invalidate_at_or_below,
                invalidate_at_or_above, non_price_invalidation, non_price_invalidated,
                next_review_date, recorded_by) ON review.long_horizon_theses TO at_desk_login;
        EXCEPTION WHEN insufficient_privilege THEN
            RAISE WARNING 'Long-horizon thesis grants skipped' USING DETAIL = SQLERRM;
        END;
        $thesis_operator$;
    """)


def downgrade() -> None:
    raise RuntimeError("long_horizon_theses is append-only and cannot be downgraded")
