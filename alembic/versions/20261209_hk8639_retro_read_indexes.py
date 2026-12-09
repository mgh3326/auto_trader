"""Index the retrospective window and ordered price reads (hk 8639)."""

from alembic import op

revision = "20261209_hk8639_retro_indexes"
down_revision = "20261209_hk8601_kr_intraday"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_decision_evidence_market_symbol_time",
        "decision_evidence",
        ["market", "symbol", "decided_at", "id"],
        schema="review",
    )
    op.create_index(
        "ix_decision_reference_prices_decision_id_id",
        "decision_reference_prices",
        ["decision_id", "id"],
        schema="review",
    )
    op.create_index(
        "ix_trade_journals_account_status_exit_date_id",
        "trade_journals",
        ["account_type", "status", "exit_date", "id"],
        schema="review",
    )


def downgrade() -> None:
    op.drop_index(
        "ix_trade_journals_account_status_exit_date_id",
        table_name="trade_journals",
        schema="review",
    )
    op.drop_index(
        "ix_decision_reference_prices_decision_id_id",
        table_name="decision_reference_prices",
        schema="review",
    )
    op.drop_index(
        "ix_decision_evidence_market_symbol_time",
        table_name="decision_evidence",
        schema="review",
    )
