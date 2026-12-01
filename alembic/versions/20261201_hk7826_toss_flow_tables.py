"""Store append-only Toss investor-flow and sector snapshots."""

# expand-contract: contract-step 7826
import sqlalchemy as sa

from alembic import op

revision = "20261201_hk7826_toss_flow"
down_revision = "20261201_hk7868_hold_drop"
branch_labels = None
depends_on = None


TABLES = (
    "toss_investor_ranking_snapshots",
    "toss_investor_ranking_rows",
    "toss_sector_tree_versions",
    "toss_sectors",
    "toss_sector_members",
    "toss_sector_ranking_snapshots",
    "toss_sector_ranking_rows",
)
WRITER_ID_HEADERS = (
    "toss_investor_ranking_snapshots",
    "toss_sector_tree_versions",
    "toss_sector_ranking_snapshots",
)
def upgrade() -> None:
    op.create_table(
        "toss_investor_ranking_snapshots",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("market", sa.Text(), nullable=False, server_default="KR"),
        sa.Column("investor", sa.Text(), nullable=False),
        sa.Column("side", sa.Text(), nullable=False),
        sa.Column("ranked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "first_received_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("clock_timestamp()"),
        ),
        sa.Column("provisional", sa.Boolean(), nullable=False),
        sa.Column("row_count", sa.Integer(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False, server_default="toss_openapi"),
        sa.CheckConstraint("market = 'KR'", name="ck_toss_investor_snapshots_market"),
        sa.CheckConstraint(
            "investor IN ('foreign', 'institution', 'individual')",
            name="ck_toss_investor_snapshots_investor",
        ),
        sa.CheckConstraint(
            "side IN ('buy', 'sell')", name="ck_toss_investor_snapshots_side"
        ),
        sa.CheckConstraint(
            "row_count BETWEEN 0 AND 100",
            name="ck_toss_investor_snapshots_count",
        ),
        sa.CheckConstraint(
            "source = 'toss_openapi'", name="ck_toss_investor_snapshots_source"
        ),
        sa.UniqueConstraint(
            "investor",
            "side",
            "ranked_at",
            name="uq_toss_investor_snapshot_provider_time",
        ),
        schema="research",
    )
    op.create_table(
        "toss_investor_ranking_rows",
        sa.Column("snapshot_id", sa.BigInteger(), nullable=False),
        sa.Column("rank", sa.Integer(), nullable=False),
        sa.Column("symbol", sa.Text(), nullable=False),
        sa.Column("amount_krw", sa.Numeric(), nullable=False),
        sa.Column("currency", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "rank BETWEEN 1 AND 100", name="ck_toss_investor_rows_rank"
        ),
        sa.CheckConstraint("symbol <> ''", name="ck_toss_investor_rows_symbol"),
        sa.CheckConstraint("amount_krw > 0", name="ck_toss_investor_rows_amount"),
        sa.CheckConstraint(
            "currency = 'KRW'", name="ck_toss_investor_rows_currency"
        ),
        sa.ForeignKeyConstraint(
            ["snapshot_id"],
            ["research.toss_investor_ranking_snapshots.id"],
            name="fk_toss_investor_rows_snapshot",
        ),
        sa.PrimaryKeyConstraint(
            "snapshot_id", "rank", name="pk_toss_investor_ranking_rows"
        ),
        schema="research",
    )
    op.create_table(
        "toss_sector_tree_versions",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("content_sha256", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "content_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_toss_sector_tree_hash",
        ),
        sa.UniqueConstraint("content_sha256", name="uq_toss_sector_tree_hash"),
        schema="research",
    )
    op.create_table(
        "toss_sectors",
        sa.Column("version_id", sa.BigInteger(), nullable=False),
        sa.Column("sector_id", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("parent_id", sa.Text()),
        sa.Column("level", sa.SmallInteger(), nullable=False),
        sa.CheckConstraint("sector_id <> ''", name="ck_toss_sectors_id"),
        sa.CheckConstraint("name <> ''", name="ck_toss_sectors_name"),
        sa.CheckConstraint("level BETWEEN 0 AND 2", name="ck_toss_sectors_level"),
        sa.CheckConstraint(
            "(level = 0 AND parent_id IS NULL) OR "
            "(level > 0 AND parent_id IS NOT NULL)",
            name="ck_toss_sectors_parent_level",
        ),
        sa.ForeignKeyConstraint(
            ["version_id"],
            ["research.toss_sector_tree_versions.id"],
            name="fk_toss_sectors_version",
        ),
        sa.ForeignKeyConstraint(
            ["version_id", "parent_id"],
            ["research.toss_sectors.version_id", "research.toss_sectors.sector_id"],
            name="fk_toss_sectors_parent",
        ),
        sa.PrimaryKeyConstraint("version_id", "sector_id", name="pk_toss_sectors"),
        schema="research",
    )
    op.create_table(
        "toss_sector_members",
        sa.Column("version_id", sa.BigInteger(), nullable=False),
        sa.Column("sector_id", sa.Text(), nullable=False),
        sa.Column("symbol", sa.Text(), nullable=False),
        sa.CheckConstraint("symbol <> ''", name="ck_toss_sector_members_symbol"),
        sa.ForeignKeyConstraint(
            ["version_id", "sector_id"],
            ["research.toss_sectors.version_id", "research.toss_sectors.sector_id"],
            name="fk_toss_sector_members_sector",
        ),
        sa.PrimaryKeyConstraint(
            "version_id", "sector_id", "symbol", name="pk_toss_sector_members"
        ),
        schema="research",
    )
    op.create_table(
        "toss_sector_ranking_snapshots",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("market", sa.Text(), nullable=False),
        sa.Column("ranking_type", sa.Text(), nullable=False),
        sa.Column("duration", sa.Text(), nullable=False),
        sa.Column("provider_time", sa.DateTime(timezone=True)),
        sa.Column("provider_time_reason", sa.Text()),
        sa.Column(
            "first_received_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("clock_timestamp()"),
        ),
        sa.Column("content_sha256", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False, server_default="toss_openapi"),
        sa.CheckConstraint("market IN ('KR', 'US')", name="ck_toss_sector_rank_market"),
        sa.CheckConstraint(
            "ranking_type IN ('TOP_GAINERS', 'MARKET_TRADING_AMOUNT')",
            name="ck_toss_sector_rank_type",
        ),
        sa.CheckConstraint(
            "duration IN ('1d', '1w', '1mo', '3mo', '6mo', '1y')",
            name="ck_toss_sector_rank_duration",
        ),
        sa.CheckConstraint(
            "(provider_time IS NOT NULL AND provider_time_reason IS NULL) OR "
            "(provider_time IS NULL AND provider_time_reason = 'not_provided')",
            name="ck_toss_sector_rank_provider_time",
        ),
        sa.CheckConstraint(
            "content_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_toss_sector_rank_hash",
        ),
        sa.CheckConstraint(
            "source = 'toss_openapi'", name="ck_toss_sector_rank_source"
        ),
        schema="research",
    )
    op.create_table(
        "toss_sector_ranking_rows",
        sa.Column("snapshot_id", sa.BigInteger(), nullable=False),
        sa.Column("rank", sa.Integer(), nullable=False),
        sa.Column("sector_id", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("change_rate", sa.Numeric()),
        sa.Column("trading_amount", sa.Numeric()),
        sa.Column("market_cap", sa.Numeric()),
        sa.Column("currency", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "rank BETWEEN 1 AND 100", name="ck_toss_sector_ranking_rows_rank"
        ),
        sa.CheckConstraint("sector_id <> ''", name="ck_toss_sector_ranking_rows_id"),
        sa.CheckConstraint("name <> ''", name="ck_toss_sector_ranking_rows_name"),
        sa.CheckConstraint(
            "currency IN ('KRW', 'USD')", name="ck_toss_sector_ranking_rows_currency"
        ),
        sa.ForeignKeyConstraint(
            ["snapshot_id"],
            ["research.toss_sector_ranking_snapshots.id"],
            name="fk_toss_sector_ranking_rows_snapshot",
        ),
        sa.PrimaryKeyConstraint(
            "snapshot_id", "rank", name="pk_toss_sector_ranking_rows"
        ),
        schema="research",
    )

    op.execute(
        "CREATE FUNCTION research.reject_toss_flow_mutation() RETURNS trigger "
        "LANGUAGE plpgsql SET search_path = pg_catalog AS $$ "
        "BEGIN RAISE EXCEPTION '% is append-only', "
        "TG_TABLE_SCHEMA || '.' || TG_TABLE_NAME USING ERRCODE = '55000'; "
        "END $$"
    )
    for table in TABLES:
        trigger = f"trg_{table}_append_only"
        op.execute(
            f"CREATE TRIGGER {trigger} BEFORE UPDATE OR DELETE OR TRUNCATE "
            f"ON research.{table} FOR EACH STATEMENT "
            "EXECUTE FUNCTION research.reject_toss_flow_mutation()"
        )
        op.execute(f"ALTER TABLE research.{table} ENABLE ALWAYS TRIGGER {trigger}")
        op.execute(
            f"""
            DO $$ BEGIN
                REVOKE ALL ON TABLE research.{table} FROM PUBLIC;
                IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles
                           WHERE rolname = 'at_marketdata_writer') THEN
                    REVOKE ALL ON TABLE research.{table} FROM at_marketdata_writer;
                    GRANT INSERT ON TABLE research.{table} TO at_marketdata_writer;
                    {"GRANT SELECT (id) ON TABLE research." + table + " TO at_marketdata_writer;" if table in WRITER_ID_HEADERS else ""}
                    {"GRANT USAGE ON SEQUENCE research." + table + "_id_seq TO at_marketdata_writer;" if table in WRITER_ID_HEADERS else ""}
                    {"GRANT SELECT (market, ranking_type, duration, content_sha256, first_received_at) ON TABLE research." + table + " TO at_marketdata_writer;" if table == "toss_sector_ranking_snapshots" else ""}
                ELSE
                    RAISE WARNING 'Toss flow writer grants skipped: at_marketdata_writer is absent';
                END IF;
                IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles
                           WHERE rolname = 'at_factortrail_reader')
                   AND EXISTS (SELECT 1 FROM pg_catalog.pg_roles
                               WHERE rolname = 'factortrail_board_login') THEN
                    REVOKE ALL ON TABLE research.{table} FROM at_factortrail_reader;
                    GRANT SELECT ON TABLE research.{table} TO at_factortrail_reader;
                ELSIF EXISTS (SELECT 1 FROM pg_catalog.pg_roles
                              WHERE rolname = 'at_factortrail_reader') THEN
                    RAISE WARNING 'Toss flow reader grants skipped: factortrail_board_login is absent';
                END IF;
                IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles
                           WHERE rolname = 'at_app') THEN
                    REVOKE ALL ON TABLE research.{table} FROM at_app;
                    GRANT SELECT ON TABLE research.{table} TO at_app;
                END IF;
            END $$
            """
        )


def downgrade() -> None:
    joined = ", ".join(f"research.{table}" for table in TABLES)
    op.execute(f"LOCK TABLE {joined} IN ACCESS EXCLUSIVE MODE")
    for table in TABLES:
        op.execute(
            f"""
            DO $$ BEGIN
                IF EXISTS (SELECT 1 FROM research.{table}) THEN
                    RAISE EXCEPTION 'cannot downgrade nonempty Toss flow table research.{table}';
                END IF;
            END $$
            """
        )
    for table in reversed(TABLES):
        op.drop_table(table, schema="research")
    op.execute("DROP FUNCTION research.reject_toss_flow_mutation()")
