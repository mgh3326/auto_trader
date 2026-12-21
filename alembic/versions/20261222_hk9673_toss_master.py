"""hk 9673: grant Fillwire the Toss symbol master and market-cap writer privileges."""

# expand-contract: contract-step 9673

from alembic import op

revision = "20261222_hk9673_toss_master"
down_revision = "20261222_hk9670_benzinga"
branch_labels = None
depends_on = None

WRITER = "at_marketdata_writer"
WRITER_LOGIN = "fillwire_marketdata_login"
VALUATIONS = "public.market_valuation_snapshots"
VALUATION_SEQUENCE = "public.market_valuation_snapshots_id_seq"
DELETE_FUNCTION = "public.reject_non_toss_market_valuation_delete"
DELETE_TRIGGER = "trg_market_valuation_snapshots_writer_toss_delete_guard"

# Fillwire PR #169. hk 9631 already grants SELECT on every universe column and
# UPDATE on name/exchange/nxt_eligible/is_active/updated_at (KR) and
# exchange/name_kr/name_en/is_active/updated_at (US); only the rest is new.
TABLE_PRIVILEGES = (
    (
        "UPDATE",
        "public.kr_symbol_universe",
        (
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
    ),
    (
        "UPDATE",
        "public.us_symbol_universe",
        (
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
    ),
    # Conflict-key and prune-predicate columns, plus the EXCLUDED references in
    # ON CONFLICT DO UPDATE. No AT migration grants these today.
    (
        "SELECT",
        VALUATIONS,
        (
            "id",
            "market",
            "symbol",
            "snapshot_date",
            "source",
            "market_cap",
            "raw_payload",
        ),
    ),
    (
        "INSERT",
        VALUATIONS,
        (
            "market",
            "symbol",
            "snapshot_date",
            "source",
            "market_cap",
            "raw_payload",
        ),
    ),
    (
        "UPDATE",
        VALUATIONS,
        ("market_cap", "raw_payload", "computed_at", "updated_at"),
    ),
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
        for privilege, table, columns in TABLE_PRIVILEGES
    ]
    statements.append(_object_statement(verb, direction, "DELETE", "TABLE", VALUATIONS))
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
        BEFORE DELETE ON {VALUATIONS}
        FOR EACH ROW
        EXECUTE FUNCTION {DELETE_FUNCTION}();
    """)


def upgrade() -> None:
    _install_delete_guard()
    _acl(grant=True)


def downgrade() -> None:
    _acl(grant=False)
    op.execute(f"DROP TRIGGER {DELETE_TRIGGER} ON {VALUATIONS}")
    op.execute(f"DROP FUNCTION {DELETE_FUNCTION}()")
