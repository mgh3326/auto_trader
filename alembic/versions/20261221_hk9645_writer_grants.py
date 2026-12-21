"""hk 9645: grant the second batch of Fillwire market-data writer columns."""

# expand-contract: contract-step 9645

from alembic import op

revision = "20261221_hk9645_writer_grants"
down_revision = "20261221_hk9631_writer_grants"
branch_labels = None
depends_on = None

WRITER = "at_marketdata_writer"
WRITER_LOGIN = "fillwire_marketdata_login"

# Read-before-write ORM queries hydrate full rows. Core inserts additionally
# read conflict-target or EXCLUDED columns and columns in RETURNING.
SELECT_COLUMNS = {
    "public.market_event_values": (
        "id",
        "event_id",
        "metric_name",
        "period",
        "actual",
        "forecast",
        "previous",
        "revised_previous",
        "unit",
        "surprise",
        "surprise_pct",
        "value_details",
        "released_at",
        "created_at",
        "updated_at",
    ),
    "public.market_event_sources": (
        "id",
        "source",
        "source_event_id",
    ),
    "public.market_event_ingestion_partitions": (
        "id",
        "source",
        "category",
        "market",
        "partition_date",
        "status",
        "event_count",
        "started_at",
        "finished_at",
        "last_error",
        "retry_count",
        "source_request_hash",
        "created_at",
        "updated_at",
    ),
    "public.research_reports": (
        "id",
        "dedup_key",
        "report_type",
        "source",
        "source_report_id",
        "title",
        "category",
        "analyst",
        "published_at_text",
        "published_date",
        "published_at",
        "first_received_at",
        "revised_at",
        "summary_text",
        "detail_url",
        "detail_title",
        "detail_subtitle",
        "detail_excerpt",
        "pdf_url",
        "pdf_filename",
        "pdf_sha256",
        "pdf_size_bytes",
        "pdf_page_count",
        "pdf_text_length",
        "symbol_candidates",
        "raw_text_policy",
        "attribution_publisher",
        "attribution_copyright_notice",
        "attribution_full_text_exported",
        "attribution_pdf_body_exported",
        "ingestion_run_id",
        "created_at",
        "updated_at",
    ),
    "public.research_report_ingestion_runs": (
        "id",
        "run_uuid",
        "payload_version",
        "source",
        "started_at",
        "finished_at",
        "exported_at",
        "report_count",
        "inserted_count",
        "skipped_count",
        "errors",
        "flags",
        "copyright_notice",
        "received_at",
    ),
    "public.kr_market_investor_net": (
        "market",
        "trade_date",
        "investor_code",
        "investor_name",
        "net_amount",
        "buy_amount",
        "sell_amount",
        "buy_quantity",
        "sell_quantity",
        "amount_unit",
        "quantity_unit",
        "source",
        "first_received_at",
    ),
    "public.kr_market_investor_net_revisions": (
        "market",
        "trade_date",
        "investor_code",
        "revision_seq",
        "basis",
        "investor_name",
        "net_amount",
        "buy_amount",
        "sell_amount",
        "buy_quantity",
        "sell_quantity",
        "amount_unit",
        "quantity_unit",
        "source",
        "first_received_at",
    ),
    "public.investor_flow_snapshots": (
        "id",
        "market",
        "symbol",
        "snapshot_date",
        "source",
        "foreign_net",
        "institution_net",
        "individual_net",
        "foreign_net_buy_rank",
        "foreign_net_sell_rank",
        "institution_net_buy_rank",
        "institution_net_sell_rank",
        "double_buy",
        "double_sell",
        "close",
        "change_rate",
        "volume",
        "foreign_holding_shares",
        "foreign_holding_rate",
        "foreign_consecutive_buy_days",
        "foreign_consecutive_sell_days",
        "institution_consecutive_buy_days",
        "institution_consecutive_sell_days",
        "individual_consecutive_buy_days",
        "individual_consecutive_sell_days",
        "collected_at",
    ),
}

INSERT_COLUMNS = {
    "public.market_event_values": (
        "event_id",
        "metric_name",
        "period",
        "actual",
        "forecast",
        "previous",
        "revised_previous",
        "unit",
        "surprise",
        "surprise_pct",
        "value_details",
        "released_at",
    ),
    "public.market_event_sources": (
        "event_id",
        "source",
        "source_event_id",
        "source_url",
        "published_at",
        "published_date",
        "published_offset",
        "published_precision",
        "first_received_at",
        "revised_at",
        "raw_hash",
    ),
    "public.market_event_ingestion_partitions": (
        "source",
        "category",
        "market",
        "partition_date",
        "status",
        "started_at",
        "finished_at",
        "last_error",
        "source_request_hash",
    ),
    "public.research_reports": (
        "dedup_key",
        "report_type",
        "source",
        "source_report_id",
        "title",
        "category",
        "analyst",
        "published_at_text",
        "published_date",
        "published_at",
        "first_received_at",
        "revised_at",
        "summary_text",
        "detail_url",
        "detail_title",
        "detail_subtitle",
        "detail_excerpt",
        "pdf_url",
        "pdf_filename",
        "pdf_sha256",
        "pdf_size_bytes",
        "pdf_page_count",
        "pdf_text_length",
        "symbol_candidates",
        "raw_text_policy",
        "attribution_publisher",
        "attribution_copyright_notice",
        "attribution_full_text_exported",
        "attribution_pdf_body_exported",
        "ingestion_run_id",
    ),
    "public.research_report_ingestion_runs": (
        "run_uuid",
        "payload_version",
        "source",
        "started_at",
        "finished_at",
        "exported_at",
        "report_count",
        "errors",
        "flags",
        "copyright_notice",
    ),
    "public.kr_market_breadth": (
        "market",
        "trade_date",
        "session_label",
        "observed_at",
        "up_count",
        "down_count",
        "flat_count",
        "total_count",
        "fetched_count",
        "complete",
        "source",
        "first_received_at",
    ),
    "public.kr_market_investor_net": (
        "market",
        "trade_date",
        "investor_code",
        "investor_name",
        "net_amount",
        "buy_amount",
        "sell_amount",
        "buy_quantity",
        "sell_quantity",
        "amount_unit",
        "quantity_unit",
        "source",
        "first_received_at",
    ),
    "public.kr_market_deposit_credit": (
        "bizdate",
        "customer_deposit",
        "credit_loan",
        "credit_loan_diff",
        "beneficiary_certificate",
        "amount_unit",
        "source",
        "first_received_at",
    ),
    "public.kr_market_investor_net_revisions": (
        "market",
        "trade_date",
        "investor_code",
        "revision_seq",
        "basis",
        "investor_name",
        "net_amount",
        "buy_amount",
        "sell_amount",
        "buy_quantity",
        "sell_quantity",
        "amount_unit",
        "quantity_unit",
        "source",
        "first_received_at",
    ),
    "public.kr_market_investor_intraday": (
        "venue",
        "market",
        "provider_at",
        "investor_code",
        "trade_date",
        "provider_time_raw",
        "investor_name",
        "net_amount",
        "buy_amount",
        "sell_amount",
        "buy_quantity",
        "sell_quantity",
        "amount_unit",
        "quantity_unit",
        "source",
        "first_received_at",
    ),
    "public.investor_flow_snapshots": (
        "market",
        "symbol",
        "snapshot_date",
        "foreign_net",
        "institution_net",
        "individual_net",
        "foreign_net_buy_rank",
        "foreign_net_sell_rank",
        "institution_net_buy_rank",
        "institution_net_sell_rank",
        "double_buy",
        "double_sell",
        "close",
        "change_rate",
        "volume",
        "foreign_holding_shares",
        "foreign_holding_rate",
        "foreign_consecutive_buy_days",
        "foreign_consecutive_sell_days",
        "institution_consecutive_buy_days",
        "institution_consecutive_sell_days",
        "individual_consecutive_buy_days",
        "individual_consecutive_sell_days",
        "source",
        "collected_at",
    ),
}

UPDATE_COLUMNS = {
    "public.market_event_values": (
        "actual",
        "forecast",
        "previous",
        "revised_previous",
        "unit",
        "surprise",
        "surprise_pct",
        "value_details",
        "released_at",
        "updated_at",
    ),
    "public.market_event_ingestion_partitions": (
        "status",
        "event_count",
        "started_at",
        "finished_at",
        "last_error",
        "retry_count",
        "source_request_hash",
        "updated_at",
    ),
    "public.research_reports": (
        "report_type",
        "source",
        "source_report_id",
        "title",
        "category",
        "analyst",
        "published_at_text",
        "published_date",
        "published_at",
        "revised_at",
        "summary_text",
        "detail_url",
        "detail_title",
        "detail_subtitle",
        "detail_excerpt",
        "pdf_url",
        "pdf_filename",
        "pdf_sha256",
        "pdf_size_bytes",
        "pdf_page_count",
        "pdf_text_length",
        "symbol_candidates",
        "raw_text_policy",
        "attribution_publisher",
        "attribution_copyright_notice",
        "attribution_full_text_exported",
        "attribution_pdf_body_exported",
        "updated_at",
    ),
    "public.research_report_ingestion_runs": (
        "finished_at",
        "inserted_count",
        "skipped_count",
        "errors",
    ),
    "public.investor_flow_snapshots": (
        "foreign_net",
        "institution_net",
        "individual_net",
        "foreign_net_buy_rank",
        "foreign_net_sell_rank",
        "institution_net_buy_rank",
        "institution_net_sell_rank",
        "double_buy",
        "double_sell",
        "close",
        "change_rate",
        "volume",
        "foreign_holding_shares",
        "foreign_holding_rate",
        "foreign_consecutive_buy_days",
        "foreign_consecutive_sell_days",
        "institution_consecutive_buy_days",
        "institution_consecutive_sell_days",
        "individual_consecutive_buy_days",
        "individual_consecutive_sell_days",
        "collected_at",
        "updated_at",
    ),
}

SEQUENCES = (
    "public.market_event_values_id_seq",
    "public.market_event_sources_id_seq",
    "public.market_event_ingestion_partitions_id_seq",
    "public.research_reports_id_seq",
    "public.research_report_ingestion_runs_id_seq",
    "public.investor_flow_snapshots_id_seq",
)


def _object_statement(
    verb: str, direction: str, privilege: str, kind: str, name: str
) -> str:
    return f"""
        IF pg_catalog.to_regclass('{name}') IS NOT NULL THEN
            {verb} {privilege} ON {kind} {name} {direction} {WRITER};
        ELSIF current_user = 'at_migration_owner' AND '{verb}' = 'GRANT' THEN
            RAISE EXCEPTION 'Missing market-data writer grant object {name}';
        END IF;
    """


def _acl(*, grant: bool) -> None:
    verb, direction = ("GRANT", "TO") if grant else ("REVOKE", "FROM")
    statements = [
        _object_statement(
            verb, direction, f"{privilege} ({', '.join(columns)})", "TABLE", table
        )
        for privilege, tables in (
            ("SELECT", SELECT_COLUMNS),
            ("INSERT", INSERT_COLUMNS),
            ("UPDATE", UPDATE_COLUMNS),
        )
        for table, columns in tables.items()
    ]
    statements.extend(
        _object_statement(verb, direction, "USAGE", "SEQUENCE", sequence)
        for sequence in SEQUENCES
    )

    role_check = (
        f"EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{WRITER}')"
    )
    warning = ""
    if grant:
        role_check += (
            f" AND EXISTS (SELECT 1 FROM pg_catalog.pg_roles "
            f"WHERE rolname = '{WRITER_LOGIN}')"
        )
        warning = (
            "ELSE RAISE WARNING "
            "'Market-data grants skipped: writer grant group or login is absent';"
        )

    op.execute(f"""
        DO $$
        BEGIN
            IF {role_check} THEN
                {"".join(statements)}
            {warning}
            END IF;
        END $$;
    """)


def upgrade() -> None:
    _acl(grant=True)


def downgrade() -> None:
    _acl(grant=False)
