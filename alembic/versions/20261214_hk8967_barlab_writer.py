"""hk 8967: let barlab write the stored KR confirmed signals.

barlab (the desktop research repository) reads pi through ``at_barlab_reader``
and, by operator decision ``decision/2026-12-14/at-signals-screeners-to-barlab``,
computes the memory-heavy batch signals itself and writes the results here.
This grants the ``at_barlab_writer`` group schema ``USAGE`` on ``public``,
``SELECT`` and ``INSERT`` on the three ``public.kr_signal_*`` tables and
``USAGE, SELECT`` on their identity sequences — nothing else: no UPDATE,
DELETE, TRUNCATE, schema-wide or default privilege. The tables' insert-only
triggers still reject UPDATE/DELETE/TRUNCATE for every role.

Grants apply only when the ``at_barlab_writer`` group exists, otherwise a
warning and nothing is granted. The migration creates no role: the production
runner ``at_migration_owner`` has ``NOCREATEROLE``. See
``docs/runbooks/barlab-postgres-writer.md``.
"""

# expand-contract: contract-step 8967
from alembic import op

revision = "20261214_hk8967_barlab_writer"
down_revision = "20261213_hk8716_research_public"
branch_labels = None
depends_on = None

ROLE = "at_barlab_writer"

TABLES = (
    "public.kr_signal_definitions",
    "public.kr_signal_runs",
    "public.kr_signal_events",
)

SEQUENCES = (
    "public.kr_signal_definitions_id_seq",
    "public.kr_signal_runs_id_seq",
    "public.kr_signal_events_id_seq",
)


def _statements(verb: str, direction: str, grant: bool) -> str:
    entries = (
        *(("TABLE", "SELECT, INSERT", name) for name in TABLES),
        *(("SEQUENCE", "USAGE, SELECT", name) for name in SEQUENCES),
    )
    return "\n".join(
        f"""
        IF pg_catalog.to_regclass('{name}') IS NOT NULL THEN
            {verb} {privileges} ON {kind} {name} {direction} {ROLE};
        ELSIF current_user = 'at_migration_owner' AND {str(grant).lower()} THEN
            RAISE EXCEPTION 'Missing barlab writer object {name}';
        END IF;
        """
        for kind, privileges, name in entries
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
                GRANT USAGE ON SCHEMA public TO {ROLE};
                {_statements("GRANT", "TO", True)}
            ELSE
                RAISE WARNING 'barlab writer grants skipped: group is absent';
            END IF;
        """
    else:
        body = f"""
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'
            ) THEN
                {_statements("REVOKE", "FROM", False)}
                REVOKE USAGE ON SCHEMA public FROM {ROLE};
                IF EXISTS (
                    SELECT 1
                    FROM pg_catalog.pg_auth_members m
                    JOIN pg_catalog.pg_roles g ON g.oid = m.roleid
                    WHERE g.rolname = '{ROLE}'
                ) THEN
                    RAISE EXCEPTION '{ROLE} still has members; revoke them before downgrade';
                END IF;
                DROP ROLE {ROLE};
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
