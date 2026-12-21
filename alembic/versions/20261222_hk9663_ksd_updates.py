"""hk 9663: allow Fillwire KIS KSD event updates and value replacement."""

# expand-contract: contract-step 9663
from alembic import op

revision = "20261222_hk9663_ksd_updates"
down_revision = "20261222_hk9658_mover_grants"
branch_labels = None
depends_on = None

WRITER = "at_marketdata_writer"
VALUE_DELETE_FUNCTION = "public.reject_non_ksd_market_event_value_delete"
VALUE_DELETE_TRIGGER = "trg_market_event_values_writer_ksd_delete_guard"
# Frozen hk 9648 allowlists so downgrade restores the original function.
NOTICE_COLUMNS = frozenset(
    """
    title event_date symbol release_time_utc release_time_local source_timezone
    time_hint status source_url raw_payload_json fetched_at provider_created_at
    provider_created_raw provider_updated_at provider_updated_raw updated_at
""".split()
)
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
# Fillwire PR #166, public.market_events UPDATE columns.
KSD_COLUMNS = frozenset(
    """
    country currency symbol company_name title event_date source_timezone
    time_hint status raw_payload_json fetched_at updated_at
""".split()
)


def _column_array(columns: frozenset[str]) -> str:
    return "ARRAY[" + ", ".join(f"'{column}'" for column in sorted(columns)) + "]"


def _replace_guard(*, ksd: bool) -> None:
    sources = "'upbit_notice', 'bithumb_notice', 'dart', 'finnhub'"
    message = (
        "at_marketdata_writer may update only crypto notice, DART, or Finnhub rows"
    )
    ksd_case = ""
    if ksd:
        sources += ", 'kis_ksd'"
        message = "at_marketdata_writer may update only crypto notice, DART, Finnhub, or KIS KSD rows"
        ksd_case = (
            f"WHEN OLD.source IN ('kis_ksd') THEN {_column_array(KSD_COLUMNS)}\n"
            "                    "
        )

    # Fillwire matches the source list in the first IF against pg_proc.prosrc.
    op.execute(f"""
        CREATE OR REPLACE FUNCTION public.reject_non_notice_market_event_update()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            writer_member boolean;
            allowed_columns text[];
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
            IF COALESCE(writer_member, false) THEN
                allowed_columns := CASE
                    WHEN OLD.source IN ('dart') THEN {_column_array(DART_COLUMNS)}
                    WHEN OLD.source IN ('finnhub') THEN {_column_array(FINNHUB_COLUMNS)}
                    {ksd_case}ELSE {_column_array(NOTICE_COLUMNS)}
                END;
                IF (pg_catalog.to_jsonb(NEW) - allowed_columns)
                   IS DISTINCT FROM (pg_catalog.to_jsonb(OLD) - allowed_columns) THEN
                    RAISE EXCEPTION 'at_marketdata_writer update changes a column outside the source allowlist';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$;
    """)


def _install_value_delete_guard() -> None:
    op.execute(f"""
        CREATE FUNCTION {VALUE_DELETE_FUNCTION}()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            writer_member boolean;
        BEGIN
            SELECT pg_catalog.pg_has_role(current_user, writer.oid, 'member')
                   AND NOT active_role.rolsuper
              INTO writer_member
              FROM pg_catalog.pg_roles AS writer
              JOIN pg_catalog.pg_roles AS active_role
                ON active_role.rolname = current_user
             WHERE writer.rolname = '{WRITER}';

            IF COALESCE(writer_member, false) THEN
                IF NOT EXISTS (
                    SELECT 1
                      FROM public.market_events AS event
                     WHERE event.id = OLD.event_id AND event.source = 'kis_ksd'
                       FOR SHARE
                ) THEN
                    RAISE EXCEPTION 'at_marketdata_writer may delete only KIS KSD event values';
                END IF;
            END IF;
            RETURN OLD;
        END;
        $$;
    """)
    op.execute(f"""
        CREATE TRIGGER {VALUE_DELETE_TRIGGER}
        BEFORE DELETE ON public.market_event_values
        FOR EACH ROW
        EXECUTE FUNCTION {VALUE_DELETE_FUNCTION}();
    """)


def _acl(*, grant: bool) -> None:
    verb, direction = ("GRANT", "TO") if grant else ("REVOKE", "FROM")
    columns = ", ".join(
        sorted(KSD_COLUMNS - NOTICE_COLUMNS - DART_COLUMNS - FINNHUB_COLUMNS)
    )
    # hk 9645 already grants every KSD market_event_values UPDATE column.
    warning = (
        "ELSE RAISE WARNING 'KIS KSD write grants skipped: writer role is absent';"
        if grant
        else ""
    )
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{WRITER}') THEN
                {verb} UPDATE ({columns}) ON TABLE public.market_events {direction} {WRITER};
                {verb} DELETE ON TABLE public.market_event_values {direction} {WRITER};
            {warning}
            END IF;
        END $$;
    """)


def upgrade() -> None:
    _replace_guard(ksd=True)
    _install_value_delete_guard()
    _acl(grant=True)


def downgrade() -> None:
    _acl(grant=False)
    op.execute(f"DROP TRIGGER {VALUE_DELETE_TRIGGER} ON public.market_event_values")
    op.execute(f"DROP FUNCTION {VALUE_DELETE_FUNCTION}()")
    _replace_guard(ksd=False)
