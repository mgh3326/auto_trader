"""Add insert-only TradingView alert observations (hk 7406)."""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261129_hk7406_tv_alerts"
down_revision: str | Sequence[str] | None = (
    "20261129_hk7326_dbsec_md",
    "20261129_hk7360_us_pfwd",
)
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "tradingview_alerts",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("signal_id", sa.Text(), nullable=False),
        sa.Column("strategy", sa.Text(), nullable=False),
        sa.Column("strategy_version", sa.Text(), nullable=False),
        sa.Column("symbol", sa.Text(), nullable=False),
        sa.Column("timeframe", sa.Text(), nullable=False),
        sa.Column("bar_close", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("side", sa.Text(), nullable=False),
        sa.Column("price", sa.Numeric(28, 12), nullable=False),
        sa.Column("alert_fired_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column(
            "received_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("signal_id", name="uq_tradingview_alerts_signal_id"),
        schema="research",
    )
    op.create_index(
        "ix_tradingview_alerts_contract_bar_close",
        "tradingview_alerts",
        ["strategy", "strategy_version", "symbol", "timeframe", "bar_close"],
        schema="research",
    )
    op.create_table(
        "tradingview_alert_duplicates",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "signal_id",
            sa.Text(),
            sa.ForeignKey(
                "research.tradingview_alerts.signal_id",
                ondelete="RESTRICT",
                name="fk_tradingview_alert_duplicates_signal_id",
            ),
            nullable=False,
        ),
        sa.Column(
            "received_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        schema="research",
    )
    op.create_index(
        "ix_tradingview_alert_duplicates_received_at",
        "tradingview_alert_duplicates",
        ["received_at"],
        schema="research",
    )
    # expand-contract: contract-step 7406
    op.execute(
        """DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app') THEN
        GRANT USAGE ON SCHEMA research TO at_app;
        GRANT SELECT, INSERT ON research.tradingview_alerts TO at_app;
        GRANT USAGE, SELECT ON SEQUENCE research.tradingview_alerts_id_seq TO at_app;
        GRANT SELECT, INSERT ON research.tradingview_alert_duplicates TO at_app;
        GRANT USAGE, SELECT ON SEQUENCE research.tradingview_alert_duplicates_id_seq TO at_app;
        END IF; END $$"""
    )


def downgrade() -> None:
    op.execute(
        "LOCK TABLE research.tradingview_alerts, "
        "research.tradingview_alert_duplicates IN ACCESS EXCLUSIVE MODE"
    )
    op.execute(
        """DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM research.tradingview_alerts LIMIT 1)
           OR EXISTS (SELECT 1 FROM research.tradingview_alert_duplicates LIMIT 1) THEN
            RAISE EXCEPTION 'TradingView alert history contains rows; refusing downgrade';
        END IF;
        END $$"""
    )
    op.drop_index(
        "ix_tradingview_alert_duplicates_received_at",
        table_name="tradingview_alert_duplicates",
        schema="research",
    )
    op.drop_table("tradingview_alert_duplicates", schema="research")
    op.drop_index(
        "ix_tradingview_alerts_contract_bar_close",
        table_name="tradingview_alerts",
        schema="research",
    )
    op.drop_table("tradingview_alerts", schema="research")
