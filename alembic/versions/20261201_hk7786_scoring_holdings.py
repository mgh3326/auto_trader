"""Store append-only holdings observations for candidate scoring."""

# expand-contract: expand-step 7786

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "20261201_hk7786_scoring_holdings"
down_revision = "20261201_hk7715_market_events"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "candidate_scoring_holdings",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("broker", sa.Text(), nullable=False),
        sa.Column("account", sa.Text(), nullable=False),
        sa.Column("market", sa.Text(), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("clock_timestamp()"),
        ),
        sa.Column("holdings", JSONB(), nullable=False),
        sa.Column("cash", JSONB(), nullable=False),
        sa.Column("reasons", JSONB(), nullable=False),
        sa.CheckConstraint(
            "(broker IN ('kis', 'toss') AND market IN ('kr', 'us')) "
            "OR (broker = 'upbit' AND market = 'crypto')",
            name="ck_candidate_scoring_holdings_broker_market",
        ),
        schema="review",
    )
    op.create_index(
        "ix_candidate_scoring_holdings_market_observed",
        "candidate_scoring_holdings",
        ["market", sa.text("observed_at DESC")],
        schema="review",
    )
    op.create_table(
        "candidate_scoring_holdings_publications",
        sa.Column(
            "snapshot_id",
            sa.BigInteger(),
            sa.ForeignKey("review.candidate_scoring_holdings.id"),
            primary_key=True,
        ),
        sa.Column(
            "published_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("clock_timestamp()"),
        ),
        schema="review",
    )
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
