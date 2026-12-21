"""hk 9658: grant Fillwire insert access to intraday mover tables."""

# expand-contract: contract-step 9658

from alembic import op

revision = "20261222_hk9658_mover_grants"
down_revision = "20261222_hk9652_breadth_lookup"
branch_labels = None
depends_on = None

WRITER = "at_marketdata_writer"
WRITER_LOGIN = "fillwire_marketdata_login"

SELECT_COLUMNS = {
    # hk 9626 already grants symbol on snapshots. Keep its ownership separate so
    # this migration's downgrade cannot revoke the news writer's existing grant.
    "public.invest_momentum_event_snapshots": (
        "surface",
        "snapshot_at",
        "trade_type",
        "market_type",
        "order_type",
    ),
    "public.invest_momentum_event_runs": ("run_id", "surface"),
}

INSERT_COLUMNS = {
    "public.invest_momentum_event_snapshots": (
        "snapshot_at",
        "trading_date",
        "source",
        "surface",
        "market",
        "trade_type",
        "market_type",
        "order_type",
        "rank",
        "symbol",
        "name",
        "price",
        "change_amount",
        "change_rate",
        "volume",
        "trade_value",
        "market_cap",
        "asset_type",
        "first_received_at",
        "field_reasons",
        "raw_payload",
    ),
    "public.invest_momentum_event_runs": (
        "run_id",
        "snapshot_at",
        "trading_date",
        "surface",
        "status",
        "reason",
        "row_count",
    ),
}

SEQUENCES = (
    "public.invest_momentum_event_snapshots_id_seq",
    "public.invest_momentum_event_runs_id_seq",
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
            verb, direction, f"SELECT ({', '.join(columns)})", "TABLE", table
        )
        for table, columns in SELECT_COLUMNS.items()
    ]
    statements.extend(
        _object_statement(
            verb, direction, f"INSERT ({', '.join(columns)})", "TABLE", table
        )
        for table, columns in INSERT_COLUMNS.items()
    )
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
