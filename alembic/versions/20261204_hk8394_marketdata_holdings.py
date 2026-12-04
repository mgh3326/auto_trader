"""Grant the market-data writer read access to Upbit account snapshots."""

# expand-contract: contract-step 8394
from alembic import op

revision = "20261204_hk8394_mdata_holdings"
down_revision = "20261204_hk8385_dp"
branch_labels = None
depends_on = None

ROLE = "at_marketdata_writer"
TABLE = "review.account_value_snapshots"


def _acl(*, grant: bool) -> None:
    verb, direction = ("GRANT", "TO") if grant else ("REVOKE", "FROM")
    missing_role = (
        f"ELSE RAISE WARNING 'Market-data grants skipped: {ROLE} is absent';"
        if grant
        else ""
    )
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'
            ) THEN
                {verb} USAGE ON SCHEMA review {direction} {ROLE};
                {verb} SELECT ON TABLE {TABLE} {direction} {ROLE};
            {missing_role}
            END IF;
        END $$
    """)


def upgrade() -> None:
    _acl(grant=True)


def downgrade() -> None:
    _acl(grant=False)
