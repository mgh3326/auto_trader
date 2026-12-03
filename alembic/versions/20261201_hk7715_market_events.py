"""Grant the market-data writer insert-only access to market events."""

# expand-contract: contract-step 7715
from alembic import op

revision = "20261201_hk7715_market_events"
down_revision = "20261201_hk7441_pilot_safety"
branch_labels = None
depends_on = None


def _acl(*, grant: bool) -> None:
    verb, direction = ("GRANT", "TO") if grant else ("REVOKE", "FROM")
    permission_guard = (
        """
                IF pg_catalog.has_any_column_privilege(
                    'at_marketdata_writer', 'public.market_events', 'UPDATE'
                ) OR pg_catalog.has_table_privilege(
                    'at_marketdata_writer', 'public.market_events', 'DELETE'
                ) THEN
                    RAISE EXCEPTION 'at_marketdata_writer already has UPDATE or DELETE on public.market_events';
                END IF;
        """
        if grant
        else ""
    )
    missing_role = (
        "ELSE RAISE WARNING 'Market-data grants skipped: at_marketdata_writer is absent';"
        if grant
        else ""
    )
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'at_marketdata_writer'
            ) THEN
                {permission_guard}
                {verb} SELECT, INSERT ON TABLE public.market_events {direction} at_marketdata_writer;
                {verb} USAGE ON SEQUENCE public.market_events_id_seq {direction} at_marketdata_writer;
            {missing_role}
            END IF;
        END $$
    """)


def upgrade() -> None:
    _acl(grant=True)


def downgrade() -> None:
    _acl(grant=False)
