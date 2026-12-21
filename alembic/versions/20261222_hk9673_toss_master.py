"""hk 9673: grant Fillwire Toss symbol master write access."""

# expand-contract: contract-step 9673

from alembic import op

revision = "20261222_hk9673_toss_master"
down_revision = "20261222_hk9670_benzinga"
branch_labels = None
depends_on = None

WRITER = "at_marketdata_writer"
WRITER_LOGIN = "fillwire_marketdata_login"
DELETE_FUNCTION = "public.reject_non_toss_market_valuation_delete"
DELETE_TRIGGER = "trg_market_valuation_writer_toss_delete_guard"
WRITE_FUNCTION = "public.reject_non_toss_market_valuation_write"
WRITE_TRIGGER = "trg_market_valuation_writer_toss_write_guard"

UNIVERSE_UPDATE_COLUMNS = {
    "public.kr_symbol_universe": (
        "security_type",
        "is_common_share",
        "listing_status",
        "list_date",
        "delist_date",
        "shares_outstanding",
        "leverage_factor",
        "krx_trading_suspended",
        "nxt_trading_suspended",
        "isin",
        "toss_master_updated_at",
    ),
    "public.us_symbol_universe": (
        "security_type",
        "is_common_share",
        "listing_status",
        "list_date",
        "delist_date",
        "shares_outstanding",
        "leverage_factor",
        "isin",
        "toss_master_updated_at",
        "is_common_stock",
    ),
}
VALUATION_TABLE = "public.market_valuation_snapshots"
VALUATION_SEQUENCE = "public.market_valuation_snapshots_id_seq"
VALUATION_SELECT_COLUMNS = (
    "id",
    "market",
    "symbol",
    "snapshot_date",
    "source",
    "market_cap",
    "raw_payload",
)
VALUATION_INSERT_COLUMNS = (
    "market",
    "symbol",
    "snapshot_date",
    "source",
    "market_cap",
    "raw_payload",
)
VALUATION_UPDATE_COLUMNS = (
    "market_cap",
    "raw_payload",
    "computed_at",
    "updated_at",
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


def _install_delete_guard() -> None:
    op.execute(f"""
        CREATE FUNCTION {DELETE_FUNCTION}()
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

            IF COALESCE(writer_member, false) AND OLD.source <> 'toss_openapi' THEN
                RAISE EXCEPTION 'at_marketdata_writer may delete only toss_openapi valuation rows';
            END IF;
            RETURN OLD;
        END;
        $$;
    """)
    op.execute(f"""
        CREATE TRIGGER {DELETE_TRIGGER}
        BEFORE DELETE ON public.market_valuation_snapshots
        FOR EACH ROW
        EXECUTE FUNCTION {DELETE_FUNCTION}();
    """)


def _install_write_guard() -> None:
    op.execute(f"""
        CREATE FUNCTION {WRITE_FUNCTION}()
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

            IF COALESCE(writer_member, false)
               AND (
                   NEW.source <> 'toss_openapi'
                   OR (TG_OP = 'UPDATE' AND OLD.source <> 'toss_openapi')
               ) THEN
                RAISE EXCEPTION 'at_marketdata_writer may write only toss_openapi valuation rows';
            END IF;
            RETURN NEW;
        END;
        $$;
    """)
    op.execute(f"""
        CREATE TRIGGER {WRITE_TRIGGER}
        BEFORE INSERT OR UPDATE ON public.market_valuation_snapshots
        FOR EACH ROW
        EXECUTE FUNCTION {WRITE_FUNCTION}();
    """)


def _acl(*, grant: bool) -> None:
    verb, direction = ("GRANT", "TO") if grant else ("REVOKE", "FROM")
    statements = [
        _object_statement(
            verb,
            direction,
            f"UPDATE ({', '.join(columns)})",
            "TABLE",
            table,
        )
        for table, columns in UNIVERSE_UPDATE_COLUMNS.items()
    ]
    for privilege, columns in (
        ("SELECT", VALUATION_SELECT_COLUMNS),
        ("INSERT", VALUATION_INSERT_COLUMNS),
        ("UPDATE", VALUATION_UPDATE_COLUMNS),
    ):
        statements.append(
            _object_statement(
                verb,
                direction,
                f"{privilege} ({', '.join(columns)})",
                "TABLE",
                VALUATION_TABLE,
            )
        )
    statements.append(
        _object_statement(verb, direction, "DELETE", "TABLE", VALUATION_TABLE)
    )
    statements.append(
        _object_statement(verb, direction, "USAGE", "SEQUENCE", VALUATION_SEQUENCE)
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
    _install_delete_guard()
    _install_write_guard()
    _acl(grant=True)


def downgrade() -> None:
    _acl(grant=False)
    op.execute(f"DROP TRIGGER {WRITE_TRIGGER} ON public.market_valuation_snapshots")
    op.execute(f"DROP FUNCTION {WRITE_FUNCTION}()")
    op.execute(f"DROP TRIGGER {DELETE_TRIGGER} ON public.market_valuation_snapshots")
    op.execute(f"DROP FUNCTION {DELETE_FUNCTION}()")
