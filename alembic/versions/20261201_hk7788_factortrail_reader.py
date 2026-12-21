"""Grant Factortrail's live board read-only access to its source tables."""

# expand-contract: contract-step 7788
# expand-contract: contract-step 9680
from alembic import op

revision = "20261201_hk7788_ft_reader"
down_revision = "20261201_hk7786_scoring_holdings"
branch_labels = None
depends_on = None

ROLE = "at_factortrail_reader"
LOGIN_ROLE = "factortrail_board_login"

TABLES = (
    "review.candidate_scoring_runs",
    "research.kr_candles_1m",
    "research.us_candles_1m",
    "public.crypto_candles_1m",
    "public.market_events",
    "public.market_event_values",
    "public.kr_symbol_universe",
    "public.us_symbol_universe",
    "public.upbit_symbol_universe",
)
COLUMN_SELECT = {
    "public.crypto_instruments": ("id", "venue", "venue_symbol"),
}
ALLOWED_TABLES = TABLES + tuple(COLUMN_SELECT)
# Every pg_class/pg_namespace scan in the verification blocks counts only
# non-system schemas. stock PostgreSQL grants PUBLIC UPDATE on pg_catalog.pg_settings,
# so an unscoped write scan rejects every database where the login role exists.
SYSTEM_SCHEMA_SCOPE = (
    "n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')"
    " AND left(n.nspname, 3) <> 'pg_'"
    " AND left(n.nspname, 12) <> '_timescaledb'"
)
# TimescaleDB's extension schemas without the leading underscore. Stock TimescaleDB
# grants PUBLIC USAGE and SELECT on them, so only the read and USAGE scans skip them.
EXTENSION_SCHEMA_SCOPE = (
    "n.nspname NOT IN ('timescaledb_information', 'timescaledb_experimental')"
)


def _acl(*, grant: bool) -> None:
    verb, direction = ("GRANT", "TO") if grant else ("REVOKE", "FROM")
    allowed_tables = ", ".join(f"'{name}'" for name in ALLOWED_TABLES)
    bootstrap = (
        f"""
        IF NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'
        ) THEN
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles
                WHERE rolname = current_user AND (rolsuper OR rolcreaterole)
            ) THEN
                CREATE ROLE {ROLE} NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE
                    NOREPLICATION NOBYPASSRLS;
            ELSE
                RAISE WARNING 'Factortrail reader grants skipped: {ROLE} is absent';
            END IF;
        END IF;
        """
        if grant
        else ""
    )
    group_guard = f"""
        IF EXISTS (
            SELECT 1 FROM pg_catalog.pg_roles
            WHERE rolname = '{ROLE}'
              AND (rolcanlogin OR rolinherit OR rolsuper OR rolcreatedb
                   OR rolcreaterole OR rolreplication OR rolbypassrls)
        ) THEN
            RAISE EXCEPTION '{ROLE} must be a NOLOGIN NOINHERIT unprivileged group';
        END IF;
        """
    role_guard = (
        f"""
        IF EXISTS (
            SELECT 1 FROM pg_catalog.pg_auth_members m
            JOIN pg_catalog.pg_roles r ON r.oid = m.member
            WHERE r.rolname = '{ROLE}'
        ) THEN
            RAISE EXCEPTION '{ROLE} must not inherit another role';
        END IF;
        IF EXISTS (
            SELECT 1 FROM pg_catalog.pg_auth_members m
            JOIN pg_catalog.pg_roles r ON r.oid = m.roleid
            JOIN pg_catalog.pg_roles member ON member.oid = m.member
            WHERE r.rolname = '{ROLE}'
              AND (member.rolname <> '{LOGIN_ROLE}' OR NOT m.inherit_option
                   OR m.set_option OR m.admin_option)
        ) THEN
            RAISE EXCEPTION '{ROLE} may only be inherited by {LOGIN_ROLE}';
        END IF;
        IF EXISTS (
            SELECT 1 FROM pg_catalog.pg_roles
            WHERE rolname = '{LOGIN_ROLE}'
              AND (NOT rolcanlogin OR NOT rolinherit OR rolsuper OR rolcreatedb
                   OR rolcreaterole OR rolreplication OR rolbypassrls)
        ) THEN
            RAISE EXCEPTION '{LOGIN_ROLE} has unsafe role attributes';
        END IF;
        IF EXISTS (
            SELECT 1 FROM pg_catalog.pg_auth_members m
            JOIN pg_catalog.pg_roles member ON member.oid = m.member
            JOIN pg_catalog.pg_roles parent ON parent.oid = m.roleid
            WHERE member.rolname = '{LOGIN_ROLE}'
              AND parent.rolname <> '{ROLE}'
        ) THEN
            RAISE EXCEPTION '{LOGIN_ROLE} must inherit no role except {ROLE}';
        END IF;
        IF EXISTS (
            SELECT 1 FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f')
              AND {SYSTEM_SCHEMA_SCOPE}
              AND (
                has_table_privilege('{ROLE}', c.oid, 'INSERT')
                OR has_any_column_privilege('{ROLE}', c.oid, 'INSERT')
                OR has_table_privilege('{ROLE}', c.oid, 'UPDATE')
                OR has_any_column_privilege('{ROLE}', c.oid, 'UPDATE')
                OR has_table_privilege('{ROLE}', c.oid, 'DELETE')
                OR has_table_privilege('{ROLE}', c.oid, 'TRUNCATE')
                OR has_table_privilege('{ROLE}', c.oid, 'REFERENCES')
                OR has_any_column_privilege('{ROLE}', c.oid, 'REFERENCES')
                OR has_table_privilege('{ROLE}', c.oid, 'TRIGGER')
                OR (
                    EXISTS (
                        SELECT 1 FROM pg_catalog.pg_roles
                        WHERE rolname = '{LOGIN_ROLE}'
                    )
                    AND (
                        has_table_privilege('{LOGIN_ROLE}', c.oid, 'INSERT')
                        OR has_any_column_privilege('{LOGIN_ROLE}', c.oid, 'INSERT')
                        OR has_table_privilege('{LOGIN_ROLE}', c.oid, 'UPDATE')
                        OR has_any_column_privilege('{LOGIN_ROLE}', c.oid, 'UPDATE')
                        OR has_table_privilege('{LOGIN_ROLE}', c.oid, 'DELETE')
                        OR has_table_privilege('{LOGIN_ROLE}', c.oid, 'TRUNCATE')
                        OR has_table_privilege('{LOGIN_ROLE}', c.oid, 'REFERENCES')
                        OR has_any_column_privilege('{LOGIN_ROLE}', c.oid, 'REFERENCES')
                        OR has_table_privilege('{LOGIN_ROLE}', c.oid, 'TRIGGER')
                    )
                )
              )
        ) THEN
            RAISE EXCEPTION 'Factortrail reader or login has an effective table write privilege';
        END IF;
        IF EXISTS (
            SELECT 1 FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f')
              AND {SYSTEM_SCHEMA_SCOPE}
              AND {EXTENSION_SCHEMA_SCOPE}
              AND (n.nspname || '.' || c.relname) <> ALL (ARRAY[{allowed_tables}])
              AND (
                has_table_privilege('{ROLE}', c.oid, 'SELECT')
                OR has_any_column_privilege('{ROLE}', c.oid, 'SELECT')
                OR has_table_privilege('{LOGIN_ROLE}', c.oid, 'SELECT')
                OR has_any_column_privilege('{LOGIN_ROLE}', c.oid, 'SELECT')
              )
        ) THEN
            RAISE EXCEPTION 'Factortrail reader or login has SELECT outside the approved table list';
        END IF;
        IF EXISTS (
            SELECT 1 FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public' AND c.relname = 'crypto_instruments'
              AND (
                has_table_privilege('{ROLE}', c.oid, 'SELECT')
                OR has_table_privilege('{LOGIN_ROLE}', c.oid, 'SELECT')
              )
        ) OR EXISTS (
            SELECT 1 FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid
            WHERE n.nspname = 'public' AND c.relname = 'crypto_instruments'
              AND a.attnum > 0 AND NOT a.attisdropped
              AND a.attname NOT IN ('id', 'venue', 'venue_symbol')
              AND (
                has_column_privilege('{ROLE}', c.oid, a.attnum, 'SELECT')
                OR has_column_privilege('{LOGIN_ROLE}', c.oid, a.attnum, 'SELECT')
              )
        ) THEN
            RAISE EXCEPTION 'Factortrail crypto identity SELECT exceeds the approved columns';
        END IF;
        IF EXISTS (
            SELECT 1 FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind = 'S'
              AND {SYSTEM_SCHEMA_SCOPE}
              AND (
                has_sequence_privilege('{ROLE}', c.oid, 'SELECT')
                OR has_sequence_privilege('{ROLE}', c.oid, 'USAGE')
                OR has_sequence_privilege('{ROLE}', c.oid, 'UPDATE')
                OR has_sequence_privilege('{LOGIN_ROLE}', c.oid, 'SELECT')
                OR has_sequence_privilege('{LOGIN_ROLE}', c.oid, 'USAGE')
                OR has_sequence_privilege('{LOGIN_ROLE}', c.oid, 'UPDATE')
              )
        ) THEN
            RAISE EXCEPTION 'Factortrail reader or login has sequence privileges';
        END IF;
        IF EXISTS (
            SELECT 1 FROM pg_catalog.pg_namespace n
            WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'public', 'research', 'review')
              AND n.nspname NOT LIKE 'pg_toast%'
              AND {SYSTEM_SCHEMA_SCOPE}
              AND {EXTENSION_SCHEMA_SCOPE}
              AND has_schema_privilege('{ROLE}', n.oid, 'USAGE')
        ) OR EXISTS (
            SELECT 1 FROM pg_catalog.pg_namespace n
            WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'public', 'research', 'review')
              AND n.nspname NOT LIKE 'pg_toast%'
              AND {SYSTEM_SCHEMA_SCOPE}
              AND {EXTENSION_SCHEMA_SCOPE}
              AND has_schema_privilege('{LOGIN_ROLE}', n.oid, 'USAGE')
        ) THEN
            RAISE EXCEPTION 'Factortrail reader or login has USAGE outside approved schemas';
        END IF;
        IF EXISTS (
            SELECT 1 FROM pg_catalog.pg_namespace n
            WHERE {SYSTEM_SCHEMA_SCOPE}
              AND (
                has_schema_privilege('{ROLE}', n.oid, 'CREATE')
                OR has_schema_privilege('{LOGIN_ROLE}', n.oid, 'CREATE')
              )
        ) THEN
            RAISE EXCEPTION 'Factortrail reader or login has schema CREATE';
        END IF;
        """
        if grant
        else ""
    )
    statements = "\n".join(
        f"""
        IF pg_catalog.to_regclass('{name}') IS NOT NULL THEN
            {verb} SELECT ON TABLE {name} {direction} {ROLE};
        ELSIF current_user = 'at_migration_owner' AND {str(grant).lower()} THEN
            RAISE EXCEPTION 'Missing Factortrail reader object {name}';
        END IF;
        """
        for name in TABLES
    )
    column_statements = "\n".join(
        f"""
        IF pg_catalog.to_regclass('{name}') IS NOT NULL THEN
            {verb} SELECT ({", ".join(columns)}) ON TABLE {name} {direction} {ROLE};
        ELSIF current_user = 'at_migration_owner' AND {str(grant).lower()} THEN
            RAISE EXCEPTION 'Missing Factortrail reader object {name}';
        END IF;
        """
        for name, columns in COLUMN_SELECT.items()
    )
    op.execute(f"""
        DO $$
        BEGIN
            {bootstrap}
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'
            ) THEN
                {group_guard}
                IF NOT EXISTS (
                    SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{LOGIN_ROLE}'
                ) THEN
                    RAISE WARNING 'Factortrail reader grants skipped: {LOGIN_ROLE} is absent';
                ELSE
                    {role_guard}
                    {verb} USAGE ON SCHEMA public, research, review {direction} {ROLE};
                    {statements}
                    {column_statements}
                END IF;
            END IF;
        END $$;
    """)


def upgrade() -> None:
    _acl(grant=True)


def downgrade() -> None:
    _acl(grant=False)
