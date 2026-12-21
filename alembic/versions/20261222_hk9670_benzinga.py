"""hk 9670: allow Fillwire Benzinga calendar updates and value replacement."""

# expand-contract: contract-step 9670
from alembic import op

revision = "20261222_hk9670_benzinga"
down_revision = "20261222_hk9663_ksd_updates"
branch_labels = None
depends_on = None

WRITER = "at_marketdata_writer"
VALUE_DELETE_FUNCTION = "public.reject_non_ksd_market_event_value_delete"
# Frozen hk 9648 and hk 9663 allowlists so downgrade restores the hk 9663 function.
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
KSD_COLUMNS = frozenset(
    """
    country currency symbol company_name title event_date source_timezone
    time_hint status raw_payload_json fetched_at updated_at
""".split()
)
# Fillwire PR #168, public.market_events UPDATE columns.
BENZINGA_COLUMNS = frozenset(
    """
    country event_date symbol symbols company_name title currency source_url status
    source_timezone time_hint importance fiscal_year fiscal_quarter
    provider_created_at provider_created_raw provider_updated_at
    provider_updated_raw fetched_at raw_payload_json release_time_utc
    release_time_local published_date published_precision published_at
    published_offset updated_at
""".split()
)


def _column_array(columns: frozenset[str]) -> str:
    return "ARRAY[" + ", ".join(f"'{column}'" for column in sorted(columns)) + "]"


def _replace_guard(*, benzinga: bool) -> None:
    sources = "'upbit_notice', 'bithumb_notice', 'dart', 'finnhub', 'kis_ksd'"
    message = (
        "at_marketdata_writer may update only crypto notice, DART, Finnhub, "
        "or KIS KSD rows"
    )
    benzinga_case = ""
    if benzinga:
        sources += ", 'benzinga'"
        message = (
            "at_marketdata_writer may update only crypto notice, DART, Finnhub, "
            "KIS KSD, or Benzinga rows"
        )
        benzinga_case = (
            "WHEN OLD.source IN ('benzinga') THEN "
            f"{_column_array(BENZINGA_COLUMNS)}\n                    "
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
                    WHEN OLD.source IN ('kis_ksd') THEN {_column_array(KSD_COLUMNS)}
                    {benzinga_case}ELSE {_column_array(NOTICE_COLUMNS)}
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


def _replace_value_delete_guard(*, benzinga: bool) -> None:
    source_match = "= 'kis_ksd'"
    message = "at_marketdata_writer may delete only KIS KSD event values"
    if benzinga:
        source_match = "IN ('kis_ksd', 'benzinga')"
        message = (
            "at_marketdata_writer may delete only KIS KSD or Benzinga event values"
        )

    # CREATE OR REPLACE keeps the hk 9663 trigger bound and enabled.
    op.execute(f"""
        CREATE OR REPLACE FUNCTION {VALUE_DELETE_FUNCTION}()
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
                     WHERE event.id = OLD.event_id AND event.source {source_match}
                       FOR SHARE
                ) THEN
                    RAISE EXCEPTION '{message}';
                END IF;
            END IF;
            RETURN OLD;
        END;
        $$;
    """)


def _acl(*, grant: bool) -> None:
    verb, direction = ("GRANT", "TO") if grant else ("REVOKE", "FROM")
    columns = ", ".join(
        sorted(
            BENZINGA_COLUMNS
            - NOTICE_COLUMNS
            - DART_COLUMNS
            - FINNHUB_COLUMNS
            - KSD_COLUMNS
        )
    )
    # Every other Fillwire PR #168 privilege is already held: table SELECT/INSERT
    # (hk 7715), values and partitions (hk 9645), revisions (hk 9607) and value
    # DELETE (hk 9663).
    warning = (
        "ELSE RAISE WARNING 'Benzinga write grants skipped: writer role is absent';"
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
    _replace_guard(benzinga=True)
    _replace_value_delete_guard(benzinga=True)
    _acl(grant=True)


def downgrade() -> None:
    _acl(grant=False)
    _replace_value_delete_guard(benzinga=False)
    _replace_guard(benzinga=False)
