"""hk 8857: let the market-data writer upgrade first receipts on operational minutes.

Grants UPDATE on the receipt-upgrade columns of ``public.kr_candles_1m`` and
``public.us_candles_1m`` to the NOLOGIN group ``at_marketdata_writer``: the same
column list that ``at_app`` already holds from hk 8715. The direct writer
(fillwire hk 8719) uses ``ON CONFLICT ... DO UPDATE`` on those columns to attach
a first-receipt to a cache or legacy row. The guard triggers are unchanged, so
the update fence still decides what an UPDATE may change. The grant is column
UPDATE only, with no table-wide UPDATE, no write on any other column, and no
sequence or schema grant. The role's table SELECT and INSERT come from hk 7488.

Conditional the same way as hk 8394: applied only when the group exists, otherwise
a warning and no grant. Downgrade revokes exactly these column grants.
"""

# expand-contract: contract-step 8857
from alembic import op

revision = "20261214_hk8857_writer_receipt_grant"
down_revision = "20261213_hk8847_ft_market_grants"
branch_labels = None
depends_on = None

ROLE = "at_marketdata_writer"

RECEIPT_COLUMNS = (
    "session_segment",
    "source",
    "retrieved_at",
    "batch_id",
    "receipt_ohlcv",
)

# (table, session-day column). Same column set the hk 8715 cutover grants to at_app.
MINUTE_TABLES = (
    ("public.kr_candles_1m", "session_date_kst"),
    ("public.us_candles_1m", "session_date"),
)


def _column_list(day: str) -> str:
    return ", ".join((day, *RECEIPT_COLUMNS))


def _statements(verb: str, direction: str, grant: bool) -> str:
    return "\n".join(
        f"""
        IF pg_catalog.to_regclass('{name}') IS NOT NULL THEN
            {verb} UPDATE ({_column_list(day)}) ON TABLE {name} {direction} {ROLE};
        ELSIF current_user = 'at_migration_owner' AND {str(grant).lower()} THEN
            RAISE EXCEPTION 'Missing operational minute table {name}';
        END IF;
        """
        for name, day in MINUTE_TABLES
    )


def _acl(*, grant: bool) -> None:
    if grant:
        body = f"""
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'
            ) THEN
                {_statements("GRANT", "TO", True)}
            ELSE
                RAISE WARNING 'Market-data grants skipped: {ROLE} is absent';
            END IF;
        """
    else:
        body = f"""
            IF EXISTS (
                SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{ROLE}'
            ) THEN
                {_statements("REVOKE", "FROM", False)}
            END IF;
        """
    op.execute(f"""
        DO $$
        BEGIN
            {body}
        END $$;
    """)


def upgrade() -> None:
    _acl(grant=True)


def downgrade() -> None:
    _acl(grant=False)
