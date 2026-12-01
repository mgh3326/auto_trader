"""Store append-only holdings observations for candidate scoring."""

# expand-contract: expand-step 7786

from alembic import op

revision = "20261201_hk7786_scoring_holdings"
down_revision = "20261201_hk7715_market_events"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE review.candidate_scoring_holdings (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            broker text NOT NULL,
            account text NOT NULL,
            market text NOT NULL,
            observed_at timestamptz NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            holdings jsonb NOT NULL,
            cash jsonb NOT NULL,
            reasons jsonb NOT NULL,
            CHECK ((broker IN ('kis', 'toss') AND market IN ('kr', 'us'))
                   OR (broker = 'upbit' AND market = 'crypto'))
        )
    """)
    op.execute("""
        CREATE INDEX ix_candidate_scoring_holdings_market_observed
        ON review.candidate_scoring_holdings (market, observed_at DESC)
    """)
    op.execute("""
        CREATE TABLE review.candidate_scoring_holdings_publications (
            snapshot_id bigint PRIMARY KEY
                REFERENCES review.candidate_scoring_holdings(id),
            published_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    # expand-contract: contract-step 7786
    op.execute("""
        CREATE TRIGGER trg_candidate_scoring_holdings_append_only
        BEFORE UPDATE OR DELETE OR TRUNCATE ON review.candidate_scoring_holdings
        FOR EACH STATEMENT EXECUTE FUNCTION review.reject_candidate_scoring_mutation()
    """)
    # expand-contract: contract-step 7786
    op.execute("""
        CREATE TRIGGER trg_scoring_holdings_publications_append_only
        BEFORE UPDATE OR DELETE OR TRUNCATE ON review.candidate_scoring_holdings_publications
        FOR EACH STATEMENT EXECUTE FUNCTION review.reject_candidate_scoring_mutation()
    """)
    # expand-contract: contract-step 7786
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
                GRANT SELECT, INSERT ON review.candidate_scoring_holdings,
                    review.candidate_scoring_holdings_publications TO at_app;
            END IF;
        END $$
    """)


def downgrade():
    op.execute("LOCK TABLE review.candidate_scoring_holdings IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM review.candidate_scoring_holdings) THEN
                RAISE EXCEPTION 'cannot downgrade with stored scoring holdings';
            END IF;
        END $$
    """)
    op.execute("DROP TABLE review.candidate_scoring_holdings_publications")
    op.execute("DROP TABLE review.candidate_scoring_holdings")
