"""hk 9050: let the barlab reader read KR screener input tables.

barlab (hk 8974) reads the valuation, fundamentals, collection observation and
financial statement inputs in the five relations below for its KR preset
screener and sector grades. Grant ``SELECT`` only on this explicit list to the
``at_barlab_reader`` group. No write, sequence, schema or future-table grant.

Grants follow hk 9039/9044: applied only when both the group and
``barlab_reader_login`` exist, otherwise a warning and nothing is granted.
The migration creates no role; see ``docs/runbooks/barlab-postgres-reader.md``.
Downgrade revokes exactly these five grants.
"""

# expand-contract: contract-step 9050
from alembic import op

revision = "20261215_hk9050_barlab_input"
down_revision = "20261215_hk9044_barlab_grants"
branch_labels = None
depends_on = None

ROLE = "at_barlab_reader"
LOGIN_ROLE = "barlab_reader_login"

TABLES = (
    "public.market_valuation_snapshots",
    "public.financial_fundamentals_snapshots",
    "public.financial_statement_confirmations",
    "public.collection_observations",
    "public.financial_statement_values",
)


def _statements(verb: str, direction: str, grant: bool) -> str:
    return "\n".join(
        f"""
        IF pg_catalog.to_regclass('{name}') IS NOT NULL THEN
            {verb} SELECT ON TABLE {name} {direction} {ROLE};
        ELSIF current_user = 'at_migration_owner' AND {str(grant).lower()} THEN
            RAISE EXCEPTION 'Missing barlab reader object {name}';
        END IF;
        """
        for name in TABLES
    )


def _acl(*, grant: bool) -> None:
    if grant:
        body = f"""
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles
                WHERE rolname = '{ROLE}'
                  AND (rolcanlogin OR rolinherit OR rolsuper OR rolcreatedb
                       OR rolcreaterole OR rolreplication OR rolbypassrls)
            ) THEN
                RAISE EXCEPTION '{ROLE} must be a NOLOGIN NOINHERIT unprivileged group';
            END IF;
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'
            ) AND EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{LOGIN_ROLE}'
            ) THEN
                {_statements("GRANT", "TO", True)}
            ELSE
                RAISE WARNING 'barlab reader public grants skipped: group or login is absent';
            END IF;
        """
    else:
        body = f"""
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'
            ) THEN
                {_statements("REVOKE", "FROM", False)}
            END IF;
        """
    op.execute(f"""
        DO $$
        BEGIN
            {body}
        END $$;
    """)


def upgrade() -> None:
    _acl(grant=True)


def downgrade() -> None:
    _acl(grant=False)
