"""Add append-only DB Securities mini futures observations."""

# expand-contract: contract-step 7326

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "20261129_hk7326_dbsec_md"
down_revision = "20261129_hk5421_sleeve_kiwoom_us"
branch_labels = None
depends_on = None

_DAY = "dbsec_mini_futures_day_quotes"
_NIGHT = "dbsec_mini_futures_night_events"


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION research.dbsec_marketdata_insert_only() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'DB Securities market data is insert-only'
                USING ERRCODE = 'restrict_violation';
        END;
        $$
    """)
    for table, clock_constraint in (
        (
            _DAY,
            "api_id = 'FOPRICE' AND provider_date IS NULL AND provider_time IS NULL",
        ),
        (
            _NIGHT,
            "provider_time IS NOT NULL AND "
            "((api_id = 'F40' AND provider_date IS NOT NULL) OR "
            "(api_id = 'F41' AND provider_date IS NULL))",
        ),
    ):
        op.create_table(
            table,
            sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
            sa.Column("api_id", sa.String(7), nullable=False),
            sa.Column("symbol", sa.String(8), nullable=False),
            sa.Column("provider_date", sa.Date()),
            sa.Column("provider_time", sa.Time()),
            sa.Column("first_received_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("market_data", JSONB, nullable=False),
            sa.CheckConstraint(clock_constraint, name=f"ck_{table}_clock"),
            schema="research",
        )
        op.create_index(
            f"ix_{table}_pit", table, ["symbol", "first_received_at"], schema="research"
        )
        op.execute(f"""
            CREATE TRIGGER dbsec_no_mutation BEFORE UPDATE OR DELETE ON research.{table}
            FOR EACH ROW EXECUTE FUNCTION research.dbsec_marketdata_insert_only()
        """)
        op.execute(f"""
            CREATE TRIGGER dbsec_no_truncate BEFORE TRUNCATE ON research.{table}
            FOR EACH STATEMENT EXECUTE FUNCTION research.dbsec_marketdata_insert_only()
        """)
        op.execute(f"""
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
                    GRANT SELECT, INSERT ON research.{table} TO at_app;
                END IF;
            END;
            $$
        """)


def downgrade() -> None:
    op.execute(
        f"LOCK TABLE research.{_DAY}, research.{_NIGHT} IN ACCESS EXCLUSIVE MODE"
    )
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM research.{_DAY}) THEN
                RAISE EXCEPTION 'refusing to downgrade: research.{_DAY} contains observations';
            END IF;
            IF EXISTS (SELECT 1 FROM research.{_NIGHT}) THEN
                RAISE EXCEPTION 'refusing to downgrade: research.{_NIGHT} contains observations';
            END IF;
        END;
        $$
    """)
    op.drop_table(_NIGHT, schema="research")
    op.drop_table(_DAY, schema="research")
    op.execute("DROP FUNCTION research.dbsec_marketdata_insert_only()")
