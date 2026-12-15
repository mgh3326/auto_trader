"""hk 9058: grant barlab access to invest screener snapshots.

The snapshot builder upserts rows within its five-session retention window.
The reader needs SELECT for --compare; the writer can insert and update only
the explicitly listed calculated columns. DELETE remains in the AT runtime.
Grants are conditional on both the NOLOGIN group and dedicated login; missing
roles produce a warning and no grant. Downgrade revokes exactly these grants.
"""

# expand-contract: contract-step 9058
from alembic import op

revision = "20261215_hk9058_barlab_snaps"
down_revision = "20261215_hk9050_barlab_input"
branch_labels = None
depends_on = None

WRITER = "at_barlab_writer"
WRITER_LOGIN = "barlab_writer_login"
READER = "at_barlab_reader"
READER_LOGIN = "barlab_reader_login"
TABLE = "public.invest_screener_snapshots"
SEQUENCE = "public.invest_screener_snapshots_id_seq"
DATE_GUARD_FUNCTION = "public.reject_future_invest_screener_snapshot_date"
DATE_GUARD_TRIGGER = "trg_invest_screener_snapshots_future_date"
UPDATE_COLUMNS = (
    "latest_close",
    "prev_close",
    "change_amount",
    "change_rate",
    "consecutive_up_days",
    "week_change_rate",
    "closes_window",
    "daily_volume",
    "daily_turnover",
    "market_cap",
    "market_cap_source",
    "market_cap_snapshot_date",
    "support_price",
    "support_kind",
    "support_strength",
    "dist_to_support_pct",
    "support_computed_at",
    "source",
    "computed_at",
    "updated_at",
)
UPDATE_COLUMN_SQL = ", ".join(UPDATE_COLUMNS)


def install_snapshot_date_guard() -> None:
    op.execute(f"""
        CREATE OR REPLACE FUNCTION {DATE_GUARD_FUNCTION}()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF NEW.snapshot_date > (now() AT TIME ZONE 'Asia/Seoul')::date + 1 THEN
                RAISE EXCEPTION 'snapshot_date exceeds the allowed Seoul date horizon'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$;
    """)
    op.execute(f"DROP TRIGGER IF EXISTS {DATE_GUARD_TRIGGER} ON {TABLE}")
    op.execute(f"""
        CREATE TRIGGER {DATE_GUARD_TRIGGER}
        BEFORE INSERT OR UPDATE ON {TABLE}
        FOR EACH ROW
        EXECUTE FUNCTION {DATE_GUARD_FUNCTION}();
    """)


def remove_snapshot_date_guard() -> None:
    op.execute(f"DROP TRIGGER IF EXISTS {DATE_GUARD_TRIGGER} ON {TABLE}")
    op.execute(f"DROP FUNCTION IF EXISTS {DATE_GUARD_FUNCTION}()")


def _table_statement(verb: str, direction: str, privilege: str, grant: bool) -> str:
    return f"""
        IF pg_catalog.to_regclass('{TABLE}') IS NOT NULL THEN
            {verb} {privilege} ON TABLE {TABLE} {direction} {{role}};
        ELSIF current_user = 'at_migration_owner' AND {str(grant).lower()} THEN
            RAISE EXCEPTION 'Missing barlab grant object {TABLE}';
        END IF;
    """


def _sequence_statement(verb: str, direction: str, grant: bool) -> str:
    return f"""
        IF pg_catalog.to_regclass('{SEQUENCE}') IS NOT NULL THEN
            {verb} USAGE, SELECT ON SEQUENCE {SEQUENCE} {direction} {{role}};
        ELSIF current_user = 'at_migration_owner' AND {str(grant).lower()} THEN
            RAISE EXCEPTION 'Missing barlab grant object {SEQUENCE}';
        END IF;
    """


def _acl(*, grant: bool) -> None:
    if grant:
        body = f"""
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles
                WHERE rolname = '{WRITER}'
                  AND (rolcanlogin OR rolinherit OR rolsuper OR rolcreatedb
                       OR rolcreaterole OR rolreplication OR rolbypassrls)
            ) THEN
                RAISE EXCEPTION '{WRITER} must be a NOLOGIN NOINHERIT unprivileged group';
            END IF;
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles
                WHERE rolname = '{READER}'
                  AND (rolcanlogin OR rolinherit OR rolsuper OR rolcreatedb
                       OR rolcreaterole OR rolreplication OR rolbypassrls)
            ) THEN
                RAISE EXCEPTION '{READER} must be a NOLOGIN NOINHERIT unprivileged group';
            END IF;
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{WRITER}')
               AND EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{WRITER_LOGIN}') THEN
                {_table_statement("GRANT", "TO", "SELECT, INSERT", True).format(role=WRITER)}
                GRANT UPDATE ({UPDATE_COLUMN_SQL}) ON TABLE {TABLE} TO {WRITER};
                {_sequence_statement("GRANT", "TO", True).format(role=WRITER)}
            ELSE
                RAISE WARNING 'barlab writer public grants skipped: group or login is absent';
            END IF;
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{READER}')
               AND EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{READER_LOGIN}') THEN
                {_table_statement("GRANT", "TO", "SELECT", True).format(role=READER)}
            ELSE
                RAISE WARNING 'barlab reader public grants skipped: group or login is absent';
            END IF;
        """
    else:
        body = f"""
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{WRITER}') THEN
                {_table_statement("REVOKE", "FROM", "SELECT, INSERT", False).format(role=WRITER)}
                REVOKE UPDATE ({UPDATE_COLUMN_SQL}) ON TABLE {TABLE} FROM {WRITER};
                {_sequence_statement("REVOKE", "FROM", False).format(role=WRITER)}
            END IF;
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{READER}') THEN
                {_table_statement("REVOKE", "FROM", "SELECT", False).format(role=READER)}
            END IF;
        """
    op.execute(f"""
        DO $$
        BEGIN
            {body}
        END $$;
    """)


def upgrade() -> None:
    install_snapshot_date_guard()
    _acl(grant=True)


def downgrade() -> None:
    _acl(grant=False)
    remove_snapshot_date_guard()
