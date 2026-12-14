"""hk 8967: let barlab write the stored KR confirmed signals.

barlab (the desktop research repository) reads pi through ``at_barlab_reader``
and, by operator decision ``decision/2026-12-14/at-signals-screeners-to-barlab``,
computes the memory-heavy batch signals itself and writes the results here.
This grants the ``at_barlab_writer`` group schema ``USAGE`` on ``public``,
``SELECT`` and ``INSERT`` on the three ``public.kr_signal_*`` tables and
``USAGE, SELECT`` on their identity sequences — nothing else: no UPDATE,
DELETE, TRUNCATE, schema-wide or default privilege. The tables' insert-only
triggers still reject UPDATE/DELETE/TRUNCATE for every role.

The same revision also grants ``at_barlab_reader`` ``SELECT`` on the three
tables (hk 8966 scope addition): barlab's ``--compare`` check runs on the read
connection and needs them. The reader grant follows the hk 8897 pattern —
applied only when both the group and ``barlab_reader_login`` exist.

Grants apply only when their roles exist, otherwise a warning and nothing is
granted for that role. The migration creates no role and never drops one: the
production runner ``at_migration_owner`` has ``NOCREATEROLE`` and does not own
the admin-created groups, so the downgrade only revokes the grants and role
removal stays a database-administrator step in
``docs/runbooks/barlab-postgres-writer.md`` and
``docs/runbooks/barlab-postgres-reader.md``.
"""

# expand-contract: contract-step 8967
from alembic import op

revision = "20261214_hk8967_barlab_writer"
down_revision = "20261213_hk8716_research_public"
branch_labels = None
depends_on = None

ROLE = "at_barlab_writer"
READER_ROLE = "at_barlab_reader"
READER_LOGIN = "barlab_reader_login"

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


def _object_blocks(
    verb: str,
    direction: str,
    grant: bool,
    role: str,
    label: str,
    entries: tuple[tuple[str, str, str], ...],
) -> str:
    return "\n".join(
        f"""
        IF pg_catalog.to_regclass('{name}') IS NOT NULL THEN
            {verb} {privileges} ON {kind} {name} {direction} {role};
        ELSIF current_user = 'at_migration_owner' AND {str(grant).lower()} THEN
            RAISE EXCEPTION 'Missing {label} object {name}';
        END IF;
        """
        for kind, privileges, name in entries
    )


def _unsafe_group_check(role: str) -> str:
    return f"""
        IF EXISTS (
            SELECT 1 FROM pg_catalog.pg_roles
            WHERE rolname = '{role}'
              AND (rolcanlogin OR rolinherit OR rolsuper OR rolcreatedb
                   OR rolcreaterole OR rolreplication OR rolbypassrls)
        ) THEN
            RAISE EXCEPTION '{role} must be a NOLOGIN NOINHERIT unprivileged group';
        END IF;
    """


def _acl(*, grant: bool) -> None:
    writer_entries = (
        *(("TABLE", "SELECT, INSERT", name) for name in TABLES),
        *(("SEQUENCE", "USAGE, SELECT", name) for name in SEQUENCES),
    )
    reader_entries = tuple(("TABLE", "SELECT", name) for name in TABLES)
    if grant:
        body = f"""
            {_unsafe_group_check(ROLE)}
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'
            ) THEN
                GRANT USAGE ON SCHEMA public TO {ROLE};
                {_object_blocks("GRANT", "TO", True, ROLE, "barlab writer", writer_entries)}
            ELSE
                RAISE WARNING 'barlab writer grants skipped: group is absent';
            END IF;
            {_unsafe_group_check(READER_ROLE)}
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{READER_ROLE}'
            ) AND EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{READER_LOGIN}'
            ) THEN
                {_object_blocks("GRANT", "TO", True, READER_ROLE, "barlab reader", reader_entries)}
            ELSE
                RAISE WARNING 'barlab reader kr_signal grants skipped: group or login is absent';
            END IF;
        """
    else:
        body = f"""
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'
            ) THEN
                {_object_blocks("REVOKE", "FROM", False, ROLE, "barlab writer", writer_entries)}
                REVOKE USAGE ON SCHEMA public FROM {ROLE};
            END IF;
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{READER_ROLE}'
            ) THEN
                {_object_blocks("REVOKE", "FROM", False, READER_ROLE, "barlab reader", reader_entries)}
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
