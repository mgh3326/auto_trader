"""hk 9648: allow source-scoped Fillwire updates to market events."""

# expand-contract: contract-step 9648
from alembic import op

revision = "20261221_hk9648_event_updates"
down_revision = "20261221_hk9645_writer_grants"
branch_labels = None
depends_on = None

WRITER = "at_marketdata_writer"
NOTICE_SOURCES = "'upbit_notice', 'bithumb_notice'"
# Frozen hk 9607 ACL. The new grant and its reversal touch only the delta.
NOTICE_COLUMNS = frozenset(
    """
    title event_date symbol release_time_utc release_time_local source_timezone
    time_hint status source_url raw_payload_json fetched_at provider_created_at
    provider_created_raw provider_updated_at provider_updated_raw updated_at
""".split()
)
# Fillwire PR #160, public.market_events UPDATE columns.
DART_COLUMNS = frozenset(
    """
    category market country symbol company_name title event_date published_date
    published_precision published_at published_offset group_key release_time_utc
    release_time_local source_timezone time_hint importance status source_url
    raw_payload_json updated_at
""".split()
)
FINNHUB_COLUMNS = frozenset(
    """
    country company_name title release_time_utc release_time_local source_timezone
    time_hint importance status source_url raw_payload_json updated_at
""".split()
)


def _column_array(columns: frozenset[str]) -> str:
    return "ARRAY[" + ", ".join(f"'{column}'" for column in sorted(columns)) + "]"


def _replace_guard(*, daily: bool) -> None:
    sources = NOTICE_SOURCES + (", 'dart', 'finnhub'" if daily else "")
    message = (
        "at_marketdata_writer may update only crypto notice, DART, or Finnhub rows"
        if daily
        else "at_marketdata_writer may update only crypto notice rows"
    )
    declaration = "allowed_columns text[];" if daily else ""
    # Compare the row values outside the source's allowlist.
    column_guard = (
        f"""
            IF COALESCE(writer_member, false) THEN
                allowed_columns := CASE
                    WHEN OLD.source IN ('dart') THEN {_column_array(DART_COLUMNS)}
                    WHEN OLD.source IN ('finnhub') THEN {_column_array(FINNHUB_COLUMNS)}
                    ELSE {_column_array(NOTICE_COLUMNS)}
                END;
                IF (pg_catalog.to_jsonb(NEW) - allowed_columns)
                   IS DISTINCT FROM (pg_catalog.to_jsonb(OLD) - allowed_columns) THEN
                    RAISE EXCEPTION 'at_marketdata_writer update changes a column outside the source allowlist';
                END IF;
            END IF;
    """
        if daily
        else ""
    )
    # Fillwire PR #162 matches the tokens of the first IF against pg_proc.prosrc.
    op.execute(f"""
        CREATE OR REPLACE FUNCTION public.reject_non_notice_market_event_update()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            writer_member boolean;
            {declaration}
        BEGIN
            SELECT pg_catalog.pg_has_role(current_user, oid, 'member')
              INTO writer_member
              FROM pg_catalog.pg_roles
             WHERE rolname = '{WRITER}';

            IF COALESCE(writer_member, false)
               AND (
                   OLD.source NOT IN ({sources})
                   OR NEW.source IS DISTINCT FROM OLD.source
               ) THEN
                RAISE EXCEPTION '{message}';
            END IF;
            {column_guard}
            RETURN NEW;
        END;
        $$;
    """)


def _acl(*, grant: bool) -> None:
    verb, direction = ("GRANT", "TO") if grant else ("REVOKE", "FROM")
    columns = ", ".join(sorted((DART_COLUMNS | FINNHUB_COLUMNS) - NOTICE_COLUMNS))
    warning = (
        "ELSE RAISE WARNING 'Market-event update grants skipped: writer role is absent';"
        if grant
        else ""
    )
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{WRITER}') THEN
                {verb} UPDATE ({columns}) ON TABLE public.market_events {direction} {WRITER};
            {warning}
            END IF;
        END $$;
    """)


def upgrade() -> None:
    _replace_guard(daily=True)
    _acl(grant=True)


def downgrade() -> None:
    _acl(grant=False)
    _replace_guard(daily=False)
