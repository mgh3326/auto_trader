"""hk 9652: let the Fillwire market-data writer look up an existing breadth slot."""

# expand-contract: contract-step 9652

from alembic import op

revision = "20261222_hk9652_breadth_lookup"
down_revision = "20261221_hk9648_event_updates"
branch_labels = None
depends_on = None

WRITER = "at_marketdata_writer"
WRITER_LOGIN = "fillwire_marketdata_login"
TABLE = "public.kr_market_breadth"

# The restart lookup under the slot lock reads exactly these columns to find
# the existing (market, trade_date) slot and keep its original observed_at.
SELECT_COLUMNS = ("market", "trade_date", "observed_at", "source")


def _acl(*, grant: bool) -> None:
    verb, direction = ("GRANT", "TO") if grant else ("REVOKE", "FROM")
    columns = ", ".join(SELECT_COLUMNS)
    role_check = (
        f"EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{WRITER}')"
    )
    warning = ""
    if grant:
        role_check += (
            f" AND EXISTS (SELECT 1 FROM pg_catalog.pg_roles "
            f"WHERE rolname = '{WRITER_LOGIN}')"
        )
        warning = (
            "ELSE RAISE WARNING "
            "'Market-data grants skipped: writer grant group or login is absent';"
        )

    op.execute(f"""
        DO $$
        BEGIN
            IF {role_check} THEN
                IF pg_catalog.to_regclass('{TABLE}') IS NOT NULL THEN
                    {verb} SELECT ({columns}) ON TABLE {TABLE} {direction} {WRITER};
                ELSIF current_user = 'at_migration_owner' AND '{verb}' = 'GRANT' THEN
                    RAISE EXCEPTION 'Missing market-data writer grant object {TABLE}';
                END IF;
            {warning}
            END IF;
        END $$;
    """)


def upgrade() -> None:
    _acl(grant=True)


def downgrade() -> None:
    _acl(grant=False)
