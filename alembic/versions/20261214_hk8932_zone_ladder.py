"""hk 8932 Binance Spot Demo candidate journal."""

# expand-contract: expand-step 8932
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261214_hk8932_zone_ladder"
down_revision = "20261214_hk8937_minute_storage"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "zone_ladder_mock_candidates",
        sa.Column("account_ref", sa.String(128), primary_key=True),
        sa.Column("candidate_key", sa.String(64), primary_key=True),
        sa.Column("symbol", sa.String(16), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("payload", JSONB(), nullable=False),
        schema="review",
        if_not_exists=True,
    )
    # expand-contract: contract-step 8932
    op.execute(
        "DO $$ BEGIN IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_app') "
        "THEN GRANT SELECT, INSERT, UPDATE ON review.zone_ladder_mock_candidates "
        "TO at_app; END IF; END $$"
    )
    op.create_index(
        "uq_zone_ladder_mock_active_symbol",
        "zone_ladder_mock_candidates",
        ["account_ref", "symbol"],
        unique=True,
        postgresql_where=sa.text("active"),
        schema="review",
        if_not_exists=True,
    )


def downgrade() -> None:
    op.execute("LOCK TABLE review.zone_ladder_mock_candidates IN ACCESS EXCLUSIVE MODE")
    op.execute(
        "DO $$ BEGIN IF EXISTS (SELECT FROM review.zone_ladder_mock_candidates) "
        "THEN RAISE EXCEPTION 'preserve the zone ladder candidate journal'; END IF; END $$"
    )
    op.drop_table("zone_ladder_mock_candidates", schema="review")
