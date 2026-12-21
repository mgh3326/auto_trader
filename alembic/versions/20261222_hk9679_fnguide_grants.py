"""hk 9679: grant the Fillwire FnGuide writer column privileges."""

# expand-contract: contract-step 9679

from alembic import op

revision = "20261222_hk9679_fnguide_grants"
down_revision = "20261222_hk9673_toss_master"
branch_labels = None
depends_on = None

WRITER = "at_marketdata_writer"
WRITER_LOGIN = "fillwire_marketdata_login"

# Fillwire PR #171 (hk 9671) privilege table. The five hk 8730 tables are
# append-only, so the writer gets SELECT and INSERT columns plus the identity
# sequences; UPDATE, DELETE and TRUNCATE stay refused by their triggers.
# ``public.kr_symbol_universe`` needs nothing new: hk 9631 already granted
# SELECT on symbol, exchange, security_type and is_active.
SELECT_COLUMNS = {
    "public.financial_statement_values": (
        "id",
        "source",
        "symbol",
        "category",
        "account_code",
        "account_name",
        "account_group",
        "qualifier",
        "period_end",
        "period_scope",
        "revision_seq",
        "value",
        "value_reason",
        "unit",
    ),
    "public.financial_statement_confirmations": (
        "id",
        "observation_id",
        "value_id",
    ),
    "public.collection_observations": (
        "id",
        "source",
        "dataset",
        "page",
        "symbol",
        "observed_date",
    ),
    "public.consensus_estimates": (
        "source",
        "symbol",
        "metric",
        "lookback",
        "observed_date",
        "revision_seq",
    ),
    "public.analyst_reports": (
        "source",
        "symbol",
        "report_hash",
    ),
}

INSERT_COLUMNS = {
    "public.financial_statement_values": (
        "source",
        "market",
        "symbol",
        "category",
        "account_code",
        "account_name",
        "account_group",
        "qualifier",
        "period_end",
        "period_scope",
        "period_label",
        "value",
        "value_reason",
        "unit",
        "digit",
        "line_level",
        "parent_account_code",
        "line_seq",
        "revision_seq",
        "observed_date",
        "first_received_at",
    ),
    "public.financial_statement_confirmations": (
        "observation_id",
        "value_id",
    ),
    "public.collection_observations": (
        "source",
        "dataset",
        "page",
        "symbol",
        "observed_date",
        "fetched_at",
        "source_url",
        "company_name",
        "status",
        "reason",
        "row_count",
    ),
    "public.consensus_estimates": (
        "source",
        "market",
        "symbol",
        "metric",
        "lookback",
        "source_label",
        "value",
        "value_reason",
        "unit",
        "digit",
        "revision_seq",
        "observed_date",
        "first_received_at",
    ),
    "public.analyst_reports": (
        "source",
        "symbol",
        "report_hash",
        "report_date",
        "broker",
        "analyst",
        "title",
        "source_report_id",
        "first_received_at",
    ),
}

SEQUENCES = (
    "public.financial_statement_values_id_seq",
    "public.financial_statement_confirmations_id_seq",
    "public.collection_observations_id_seq",
    "public.consensus_estimates_id_seq",
    "public.analyst_reports_id_seq",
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
        )
        for table, columns in tables.items()
    ]
    statements.extend(
        _object_statement(verb, direction, "USAGE, SELECT", "SEQUENCE", sequence)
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
