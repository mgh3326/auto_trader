"""hk 9005: let the barlab reader read the public ranking and KR signal tables.

hk 8716 moved the Toss investor and sector ranking tables and the KR signal tables
from ``research`` to ``public``, leaving security-invoker compatibility views under
``research``. The barlab reader keeps its hk 8897 grant on the ``research`` views, but a
security-invoker view reads the base table with the caller's privileges, so the reader
also needs ``SELECT`` on the public base tables. The KR signal tables are read by
barlab's ``--compare`` path (hk 8969).

This grants ``SELECT`` only, and only on the seven relations below, to the
``at_barlab_reader`` group. No write, sequence, schema or future-table grant. Schema
``USAGE`` on ``public`` is already granted by ``20261213_hk8897_barlab_reader``.

Grants follow hk 8897: applied only when both the group and ``barlab_reader_login``
exist, otherwise a warning and nothing is granted. The migration creates no role (the
production runner has ``NOCREATEROLE``); see ``docs/runbooks/barlab-postgres-reader.md``.
Downgrade revokes exactly these seven grants.
"""

# expand-contract: contract-step 9005
from alembic import op

revision = "20261214_hk9005_barlab_pub"
down_revision = "20261214_hk8998_cov_grant"
branch_labels = None
depends_on = None

ROLE = "at_barlab_reader"
LOGIN_ROLE = "barlab_reader_login"

TABLES = (
    "public.toss_investor_ranking_snapshots",
    "public.toss_investor_ranking_rows",
    "public.toss_sector_ranking_snapshots",
    "public.toss_sector_ranking_rows",
    "public.kr_signal_definitions",
    "public.kr_signal_runs",
    "public.kr_signal_events",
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
