"""hk 9031: let barlab write the KR market temperature and technical rating.

Operator decision ``decision/2026-12-14/at-signals-screeners-to-barlab`` moves the
KR market temperature and technical rating computation to barlab (hk 8970).
barlab writes the results through the NOLOGIN group ``at_barlab_writer``, the
same role that hk 8967 provisioned for the KR signal tables.

This grants that group ``SELECT, INSERT`` on exactly ``public.kr_market_temperature``
and ``public.technical_rating`` — nothing else: no UPDATE, DELETE, TRUNCATE,
schema-wide or default privilege. Neither table has an identity or serial
column, so there are no sequence grants. The tables' append-only triggers still
reject UPDATE, DELETE and TRUNCATE for every role.

Grants apply only when the ``at_barlab_writer`` group exists, otherwise a
warning and nothing is granted. The migration creates no role and never drops
one: the production runner ``at_migration_owner`` has ``NOCREATEROLE`` and does
not own the admin-created group, so the downgrade only revokes the grants.
"""

# expand-contract: contract-step 9031
from alembic import op

revision = "20261214_hk9031_barlab_rating"
down_revision = "20261214_hk9005_barlab_pub"
branch_labels = None
depends_on = None

ROLE = "at_barlab_writer"

TABLES = (
    "public.kr_market_temperature",
    "public.technical_rating",
)


def _statements(verb: str, direction: str, grant: bool) -> str:
    return "\n".join(
        f"""
        IF pg_catalog.to_regclass('{name}') IS NOT NULL THEN
            {verb} SELECT, INSERT ON TABLE {name} {direction} {ROLE};
        ELSIF current_user = 'at_migration_owner' AND {str(grant).lower()} THEN
            RAISE EXCEPTION 'Missing barlab writer object {name}';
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
            ) THEN
                {_statements("GRANT", "TO", True)}
            ELSE
                RAISE WARNING 'barlab rating writer grants skipped: group is absent';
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
