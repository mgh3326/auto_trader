"""hk 9044: grant barlab access to daily indicators and KR screener results.

barlab computes these append-only results outside the AT runtime. The writer
receives SELECT, INSERT on the five explicitly listed tables. The reader
already has SELECT on daily_indicators and receives it on the four KR screener
and grade tables. None of the tables has an identity or serial column, so no
sequence privileges are needed.

Each grant set is conditional on both its NOLOGIN group and dedicated login
being present. Missing roles produce a warning and no grant. The migration
creates no role; downgrade revokes exactly these privileges.
"""

# expand-contract: contract-step 9044
from alembic import op

revision = "20261215_hk9044_barlab_grants"
down_revision = "20261214_hk9039_barlab_swingread"
branch_labels = None
depends_on = None

WRITER = "at_barlab_writer"
WRITER_LOGIN = "barlab_writer_login"
READER = "at_barlab_reader"
READER_LOGIN = "barlab_reader_login"

TABLES = (
    "public.daily_indicators",
    "public.kr_screener_runs",
    "public.kr_screener_rows",
    "public.kr_grade_runs",
    "public.kr_grade_rows",
)
READER_TABLES = TABLES[1:]


def _statements(
    verb: str,
    direction: str,
    role: str,
    privileges: str,
    tables: tuple[str, ...],
    grant: bool,
) -> str:
    return "\n".join(
        f"""
        IF pg_catalog.to_regclass('{name}') IS NOT NULL THEN
            {verb} {privileges} ON TABLE {name} {direction} {role};
        ELSIF current_user = 'at_migration_owner' AND {str(grant).lower()} THEN
            RAISE EXCEPTION 'Missing barlab grant object {name}';
        END IF;
        """
        for name in tables
    )


def _acl(*, grant: bool) -> None:
    if grant:
        body = f"""
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles
                WHERE rolname = '{WRITER}'
                  AND (rolcanlogin OR rolinherit OR rolsuper OR rolcreatedb
                       OR rolcreaterole OR rolreplication OR rolbypassrls)
            ) THEN
                RAISE EXCEPTION '{WRITER} must be a NOLOGIN NOINHERIT unprivileged group';
            END IF;
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{READER}'
                  AND (rolcanlogin OR rolinherit OR rolsuper OR rolcreatedb
                       OR rolcreaterole OR rolreplication OR rolbypassrls)
            ) THEN
                RAISE EXCEPTION '{READER} must be a NOLOGIN NOINHERIT unprivileged group';
            END IF;
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{WRITER}'
            ) AND EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{WRITER_LOGIN}'
            ) THEN
                {_statements("GRANT", "TO", WRITER, "SELECT, INSERT", TABLES, True)}
            ELSE
                RAISE WARNING 'barlab writer public grants skipped: group or login is absent';
            END IF;
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{READER}'
            ) AND EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{READER_LOGIN}'
            ) THEN
                {_statements("GRANT", "TO", READER, "SELECT", READER_TABLES, True)}
            ELSE
                RAISE WARNING 'barlab reader public grants skipped: group or login is absent';
            END IF;
        """
    else:
        body = f"""
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{WRITER}'
            ) THEN
                {_statements("REVOKE", "FROM", WRITER, "SELECT, INSERT", TABLES, False)}
            END IF;
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{READER}'
            ) THEN
                {_statements("REVOKE", "FROM", READER, "SELECT", READER_TABLES, False)}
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
