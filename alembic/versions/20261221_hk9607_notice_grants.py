"""hk 9607: grant Fillwire the narrow crypto notice revision write path."""

# expand-contract: contract-step 9607
from alembic import op

revision = "20261221_hk9607_notice_grants"
down_revision = "20261221_hk9590_reader_grants"
branch_labels = None
depends_on = None

WRITER = "at_marketdata_writer"
WRITER_LOGIN = "fillwire_marketdata_login"
EVENTS_TABLE = "public.market_events"
REVISIONS_TABLE = "public.market_event_revisions"
REVISIONS_SEQUENCE = "public.market_event_revisions_id_seq"
NOTICE_UPDATE_GUARD_FUNCTION = "public.reject_non_notice_market_event_update"
NOTICE_UPDATE_GUARD_TRIGGER = "trg_market_events_writer_notice_source_guard"
EVENT_UPDATE_COLUMNS = (
    "title",
    "event_date",
    "symbol",
    "release_time_utc",
    "release_time_local",
    "source_timezone",
    "time_hint",
    "status",
    "source_url",
    "raw_payload_json",
    "fetched_at",
    "provider_created_at",
    "provider_created_raw",
    "provider_updated_at",
    "provider_updated_raw",
    "updated_at",
)
EVENT_UPDATE_COLUMN_SQL = ", ".join(EVENT_UPDATE_COLUMNS)


def _table_statement(verb: str, direction: str, privilege: str, table: str) -> str:
    return f"""
        IF pg_catalog.to_regclass('{table}') IS NOT NULL THEN
            {verb} {privilege} ON TABLE {table} {direction} {WRITER};
        ELSIF current_user = 'at_migration_owner' AND '{verb}' = 'GRANT' THEN
            RAISE EXCEPTION 'Missing crypto notice grant object {table}';
        END IF;
    """


def _sequence_statement(verb: str, direction: str) -> str:
    return f"""
        IF pg_catalog.to_regclass('{REVISIONS_SEQUENCE}') IS NOT NULL THEN
            {verb} USAGE ON SEQUENCE {REVISIONS_SEQUENCE} {direction} {WRITER};
        ELSIF current_user = 'at_migration_owner' AND '{verb}' = 'GRANT' THEN
            RAISE EXCEPTION 'Missing crypto notice grant object {REVISIONS_SEQUENCE}';
        END IF;
    """


def _install_notice_update_guard() -> None:
    op.execute(f"""
        CREATE OR REPLACE FUNCTION {NOTICE_UPDATE_GUARD_FUNCTION}()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            writer_member boolean;
        BEGIN
            SELECT pg_catalog.pg_has_role(current_user, oid, 'member')
              INTO writer_member
              FROM pg_catalog.pg_roles
             WHERE rolname = '{WRITER}';

            IF COALESCE(writer_member, false)
               AND (
                   OLD.source NOT IN ('upbit_notice', 'bithumb_notice')
                   OR NEW.source IS DISTINCT FROM OLD.source
               ) THEN
                RAISE EXCEPTION 'at_marketdata_writer may update only crypto notice rows';
            END IF;
            RETURN NEW;
        END;
        $$;
    """)
    op.execute(f"""
        CREATE TRIGGER {NOTICE_UPDATE_GUARD_TRIGGER}
        BEFORE UPDATE ON {EVENTS_TABLE}
        FOR EACH ROW
        EXECUTE FUNCTION {NOTICE_UPDATE_GUARD_FUNCTION}();
    """)


def _remove_notice_update_guard() -> None:
    op.execute(
        f"DROP TRIGGER IF EXISTS {NOTICE_UPDATE_GUARD_TRIGGER} ON {EVENTS_TABLE}"
    )
    op.execute(f"DROP FUNCTION IF EXISTS {NOTICE_UPDATE_GUARD_FUNCTION}()")


def _acl(*, grant: bool) -> None:
    if grant:
        body = f"""
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{WRITER}')
               AND EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{WRITER_LOGIN}') THEN
                {_table_statement("GRANT", "TO", "SELECT, INSERT", REVISIONS_TABLE)}
                {_table_statement("GRANT", "TO", f"UPDATE ({EVENT_UPDATE_COLUMN_SQL})", EVENTS_TABLE)}
                {_sequence_statement("GRANT", "TO")}
            ELSE
                RAISE WARNING 'Market-data grants skipped: crypto notice group or login is absent';
            END IF;
        """
    else:
        body = f"""
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{WRITER}') THEN
                {_table_statement("REVOKE", "FROM", "SELECT, INSERT", REVISIONS_TABLE)}
                {_table_statement("REVOKE", "FROM", f"UPDATE ({EVENT_UPDATE_COLUMN_SQL})", EVENTS_TABLE)}
                {_sequence_statement("REVOKE", "FROM")}
            END IF;
        """
    op.execute(f"""
        DO $$
        BEGIN
            {body}
        END $$;
    """)


def upgrade() -> None:
    _install_notice_update_guard()
    _acl(grant=True)


def downgrade() -> None:
    _acl(grant=False)
    _remove_notice_update_guard()
