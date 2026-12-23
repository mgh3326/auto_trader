"""hk 9911: exempt superusers from the market-events writer update guard.

hk 9670 tests writer membership with pg_has_role alone, and PostgreSQL answers
true for every superuser. The Python collectors connect as a superuser, so their
updates of sources outside the Fillwire writer list were rejected. The body below
is the hk 9670 body with the sibling membership test (member and not superuser),
and nothing else: the source list, the column allowlists and the message texts are
unchanged. Downgrade restores the hk 9670 body.
"""

# expand-contract: contract-step 9911
from alembic import op

revision = "20261223_hk9911_writer_guard"
down_revision = "20261222_hk9679_fnguide_grants"
branch_labels = None
depends_on = None

WRITER = "at_marketdata_writer"
# Frozen hk 9670 column allowlists, so this revision keeps them whatever later
# revisions add.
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

# The membership test of hk 9670 (the body downgrade restores) and of this revision.
MEMBERSHIP_HK9670 = f"""SELECT pg_catalog.pg_has_role(current_user, oid, 'member')
              INTO writer_member
              FROM pg_catalog.pg_roles
             WHERE rolname = '{WRITER}';"""
MEMBERSHIP_EXEMPT_SUPERUSER = f"""SELECT pg_catalog.pg_has_role(current_user, writer.oid, 'member')
                   AND NOT active_role.rolsuper
              INTO writer_member
              FROM pg_catalog.pg_roles AS writer
              JOIN pg_catalog.pg_roles AS active_role
                ON active_role.rolname = current_user
             WHERE writer.rolname = '{WRITER}';"""


def _column_array(columns: frozenset[str]) -> str:
    return "ARRAY[" + ", ".join(f"'{column}'" for column in sorted(columns)) + "]"


def _replace_guard(*, membership: str) -> None:
    sources = (
        "'upbit_notice', 'bithumb_notice', 'dart', 'finnhub', 'kis_ksd', 'benzinga'"
    )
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
            {membership}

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


def upgrade() -> None:
    _replace_guard(membership=MEMBERSHIP_EXEMPT_SUPERUSER)


def downgrade() -> None:
    _replace_guard(membership=MEMBERSHIP_HK9670)
