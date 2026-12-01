"""Allow Binance USD-M scoring holdings (hk 7850)."""

from alembic import op

revision = "20261201_hk7850_usdm_holdings"
down_revision = "20261201_hk7807_intraday_events"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(
        "ALTER TABLE review.candidate_scoring_holdings "
        "DROP CONSTRAINT ck_candidate_scoring_holdings_broker_market"
    )
    op.execute(
        "ALTER TABLE review.candidate_scoring_holdings "
        "ADD CONSTRAINT ck_candidate_scoring_holdings_broker_market CHECK "
        "((broker IN ('kis', 'toss') AND market IN ('kr', 'us')) "
        "OR (broker = 'upbit' AND market = 'crypto') "
        "OR (broker = 'binance-usdm' AND market = 'binance')) NOT VALID"
    )
    op.execute(
        "ALTER TABLE review.candidate_scoring_holdings "
        "VALIDATE CONSTRAINT ck_candidate_scoring_holdings_broker_market"
    )


def downgrade():
    op.execute("LOCK TABLE review.candidate_scoring_holdings IN ACCESS EXCLUSIVE MODE")
    op.execute(
        """
        DO $$ BEGIN
            IF EXISTS (SELECT FROM review.candidate_scoring_holdings
                       WHERE broker = 'binance-usdm') THEN
                RAISE EXCEPTION 'cannot downgrade with binance-usdm scoring holdings';
            END IF;
        END $$
        """
    )
    op.execute(
        "ALTER TABLE review.candidate_scoring_holdings "
        "DROP CONSTRAINT ck_candidate_scoring_holdings_broker_market"
    )
    op.execute(
        "ALTER TABLE review.candidate_scoring_holdings "
        "ADD CONSTRAINT ck_candidate_scoring_holdings_broker_market CHECK "
        "((broker IN ('kis', 'toss') AND market IN ('kr', 'us')) "
        "OR (broker = 'upbit' AND market = 'crypto')) NOT VALID"
    )
    op.execute(
        "ALTER TABLE review.candidate_scoring_holdings "
        "VALIDATE CONSTRAINT ck_candidate_scoring_holdings_broker_market"
    )
