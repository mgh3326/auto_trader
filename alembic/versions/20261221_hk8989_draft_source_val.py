"""Validate the widened draft source CHECK (hk 8989)."""

# expand-contract: contract-step 8989

from alembic import op

revision = "20261221_hk8989_draft_source_val"
down_revision = "20261221_hk8989_operator_draft"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # End the preceding ACCESS EXCLUSIVE transaction before the validation scan.
    with op.get_context().autocommit_block():
        op.execute(
            "ALTER TABLE review.order_drafts VALIDATE CONSTRAINT ck_order_drafts_source"
        )


def downgrade() -> None:
    # The widening revision owns the CHECK and its downgrade guard.
    pass
