"""Add the insert-only data-plane partition registry (hk 8385)."""

# expand-contract: contract-step 8385

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261204_hk8385_data_plane_partitions"
down_revision: str | Sequence[str] | None = "20261204_hk8274_final_fill"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "research.data_plane_partitions"
FUNCTION = "research.reject_data_plane_partition_mutation()"


def upgrade() -> None:
    op.execute("CREATE SCHEMA IF NOT EXISTS research")
    op.create_table(
        "data_plane_partitions",
        sa.Column("market", sa.Text(), nullable=False),
        sa.Column("dataset", sa.Text(), nullable=False),
        sa.Column("partition_date", sa.Date(), nullable=False),
        sa.Column("version", sa.Text(), nullable=False),
        sa.Column("manifest_sha256", sa.String(length=64), nullable=False),
        sa.Column("row_count", sa.BigInteger(), nullable=False),
        sa.Column("coverage_ratio", sa.Float(), nullable=True),
        sa.Column("gap_reason", sa.Text(), nullable=True),
        sa.Column("file_path", sa.Text(), nullable=False),
        sa.Column("file_sha256", sa.String(length=64), nullable=False),
        sa.Column("file_bytes", sa.BigInteger(), nullable=False),
        sa.Column("served_by", sa.Text(), nullable=True),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "first_registered_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint(
            "market",
            "dataset",
            "partition_date",
            "version",
            "manifest_sha256",
            name="pk_data_plane_partitions",
        ),
        sa.CheckConstraint("row_count >= 0", name="ck_data_plane_partitions_rows"),
        sa.CheckConstraint("file_bytes >= 0", name="ck_data_plane_partitions_bytes"),
        sa.CheckConstraint(
            "manifest_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_data_plane_partitions_manifest_sha",
        ),
        sa.CheckConstraint(
            "file_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_data_plane_partitions_file_sha",
        ),
        sa.CheckConstraint(
            "coverage_ratio IS NULL OR (coverage_ratio >= 0 AND coverage_ratio <= 1)",
            name="ck_data_plane_partitions_coverage",
        ),
        schema="research",
    )
    op.execute(f"""
        CREATE FUNCTION {FUNCTION}
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'research.data_plane_partitions is insert-only'
                USING ERRCODE = 'restrict_violation';
        END
        $$;
    """)
    op.execute(f"""
        CREATE TRIGGER trg_data_plane_partitions_insert_only
        BEFORE UPDATE OR DELETE ON {TABLE}
        FOR EACH ROW EXECUTE FUNCTION {FUNCTION};
    """)
    op.execute(f"""
        CREATE TRIGGER trg_data_plane_partitions_no_truncate
        BEFORE TRUNCATE ON {TABLE}
        FOR EACH STATEMENT EXECUTE FUNCTION {FUNCTION};
    """)
    op.execute(f"""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
                GRANT SELECT, INSERT ON {TABLE} TO at_app;
            END IF;
        END $$;
    """)


def downgrade() -> None:
    op.execute(f"LOCK TABLE {TABLE} IN ACCESS EXCLUSIVE MODE")
    connection = op.get_bind()
    count = connection.execute(sa.text(f"SELECT count(*) FROM {TABLE}")).scalar_one()
    if count:
        raise RuntimeError(
            "refusing to downgrade: research.data_plane_partitions contains records"
        )
    op.drop_table("data_plane_partitions", schema="research")
    op.execute(f"DROP FUNCTION {FUNCTION}")
