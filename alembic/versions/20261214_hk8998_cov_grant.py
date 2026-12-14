"""Grant the market-data writer Upbit minute collection coverage writes."""

# expand-contract: contract-step 8998
from alembic import op

revision = "20261214_hk8998_cov_grant"
down_revision = "20261214_hk8723_retire_bridge"
branch_labels = None
depends_on = None

ROLE = "at_marketdata_writer"
TABLE = "public.upbit_minute_collection_coverage"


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
                {verb} SELECT, INSERT ON TABLE {TABLE} {direction} {ROLE};
            {missing_role}
            END IF;
        END $$
    """)


def upgrade() -> None:
    _acl(grant=True)


def downgrade() -> None:
    _acl(grant=False)
