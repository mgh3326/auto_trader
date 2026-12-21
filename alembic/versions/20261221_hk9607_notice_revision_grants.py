"""hk 9607: grant Fillwire the narrow crypto notice revision write path."""

# expand-contract: contract-step 9607
from alembic import op

revision = "20261221_hk9607_notice_revision_grants"
down_revision = "20261221_hk9590_reader_grants"
branch_labels = None
depends_on = None

WRITER = "at_marketdata_writer"
WRITER_LOGIN = "fillwire_marketdata_login"
EVENTS_TABLE = "public.market_events"
REVISIONS_TABLE = "public.market_event_revisions"
REVISIONS_SEQUENCE = "public.market_event_revisions_id_seq"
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


def _acl(*, grant: bool) -> None:
    if grant:
        body = f"""
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{WRITER}')
               AND EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{WRITER_LOGIN}') THEN
                {_table_statement("GRANT", "TO", "SELECT, INSERT", REVISIONS_TABLE)}
                {_table_statement("GRANT", "TO", f"UPDATE ({EVENT_UPDATE_COLUMN_SQL})", EVENTS_TABLE)}
                {_sequence_statement("GRANT", "TO")}
            ELSE
                RAISE WARNING 'Crypto notice grants skipped: group or login is absent';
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
    _acl(grant=True)


def downgrade() -> None:
    _acl(grant=False)
